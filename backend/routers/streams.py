"""
Router: /api/streams

Provides stream listing, detail, preset management, recording control,
and preview URL generation, backed by MediaMTX and the SQLite DB.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlmodel import Session, select

from ..auth import get_current_active_user
from ..config import settings
from ..database import get_session
from ..models import (
    Recording,
    RecordingStatus,
    StreamPreset,
    User,
)
from ..services.mediamtx import MediaMTXClient, MediaMTXError, get_client
from ..services.rate_limiter import rate_limit
from ..services.srt_stats import get_collector

logger = logging.getLogger(__name__)

router = APIRouter(tags=["streams"])

# Starting/stopping a recording spawns a real ffmpeg process — 20/min per
# IP is generous for legitimate use (nobody toggles a recording dozens of
# times a minute) but stops a misbehaving client from spawning ffmpeg in
# a tight loop.
_recording_rate_limit = rate_limit(20, 60, scope="recording-toggle")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _mediamtx_to_stream_info(path: dict[str, Any]) -> dict[str, Any]:
    """Normalise a raw MediaMTX path item into a consistent dict."""
    source = path.get("source") or {}
    name = path.get("name", "")
    return {
        "path": name,
        "name": name,
        "publisher_id": name,
        "ready": path.get("ready", False),
        "ready_time": path.get("readyTime"),
        "readers": len(path.get("readers", [])),
        "bytes_received": path.get("bytesReceived", 0),
        "bytes_sent": path.get("bytesSent", 0),
        "source_type": source.get("type"),
        "source_address": source.get("remoteAddr"),
    }


# Port of the HTTPS front that use-portal.sh puts in front of ArenaHub (nginx, X-Forwarded-Proto: https).
HTTPS_PORT = 8443


def _preview_urls(path_name: str, request: Request | None = None) -> dict[str, str]:
    ip = settings.SERVER_IP
    # Seen over HTTPS: hand out the HTTPS watch link, so following it never sends a sign-in in the clear.
    if request is not None and request.headers.get("x-forwarded-proto") == "https":
        watch_base = f"https://{ip}:{HTTPS_PORT}"
    else:
        watch_base = f"http://{ip}:{settings.ARENA_PORT}"
    return {
        "hls_url": f"/api/hls/{path_name}/index.m3u8",
        "webrtc_url": f"{watch_base}/watch/{path_name}",
        "srt_url": f"srt://{ip}:{settings.MEDIAMTX_SRT_PORT}?streamid=read:{path_name}",
    }


# ---------------------------------------------------------------------------
# Stream listing & detail
# ---------------------------------------------------------------------------


@router.get("", summary="List all active streams")
async def list_streams(
    session: Session = Depends(get_session),
    _user: User = Depends(get_current_active_user),
    client: MediaMTXClient = Depends(get_client),
    request: Request = None,  # None when called directly (the ops assistant)
) -> list[dict[str, Any]]:
    """
    Return all MediaMTX paths enriched with DB preset metadata, live stats,
    and recording status.
    """
    try:
        raw_paths = await client.get_paths()
    except MediaMTXError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"MediaMTX unavailable: {exc.detail}",
        )

    # Multiview composite paths (mv_<hash>) are internal plumbing, not real
    # sources — they shouldn't clutter the dashboard/streams list, live or
    # not. They're surfaced separately via GET /api/multiview/jobs instead.
    raw_paths = [p for p in raw_paths if not p.get("name", "").startswith("mv_")]

    presets_by_name: dict[str, StreamPreset] = {
        p.name: p
        for p in session.exec(select(StreamPreset)).all()
    }

    collector = get_collector()

    streams = []
    for raw in raw_paths:
        info = _mediamtx_to_stream_info(raw)
        path_name = info["path"]

        # Enrich with live stats from StatsCollector (bitrate, RTT, loss)
        live_stats = collector.get_stats(path_name)
        info["bitrate_kbps"] = live_stats["bitrate_kbps"] if live_stats else 0.0
        info["rtt_ms"] = live_stats["rtt_ms"] if live_stats else 0.0
        info["packet_loss_pct"] = live_stats["packet_loss_pct"] if live_stats else 0.0

        # Check for an active recording on this path
        active_rec = session.exec(
            select(Recording).where(
                Recording.stream_path == path_name,
                Recording.status == RecordingStatus.recording,
            )
        ).first()
        info["recording"] = active_rec is not None

        preset = presets_by_name.get(path_name)
        info["preset"] = (
            {
                "id": preset.id,
                "name": preset.name,
                "description": preset.description,
                "tags": preset.tags,
                "srt_url": preset.srt_url,
            }
            if preset
            else None
        )
        info["preview_urls"] = _preview_urls(path_name, request)
        streams.append(info)

    return streams


# ---------------------------------------------------------------------------
# Presets — defined BEFORE /{path_name} so FastAPI doesn't shadow /presets
# ---------------------------------------------------------------------------


@router.post("/preset", status_code=status.HTTP_201_CREATED, summary="Save a stream preset")
async def create_preset(
    preset_in: StreamPreset,
    session: Session = Depends(get_session),
    _user: User = Depends(get_current_active_user),
) -> dict[str, Any]:
    """
    Persist a StreamPreset to the database.  The preset name should
    typically match the MediaMTX path name so that list_streams can
    enrich stream data automatically.
    """
    existing = session.exec(
        select(StreamPreset).where(StreamPreset.name == preset_in.name)
    ).first()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Preset '{preset_in.name}' already exists",
        )

    preset_in.id = None
    session.add(preset_in)
    session.commit()
    session.refresh(preset_in)
    return {
        "id": preset_in.id,
        "name": preset_in.name,
        "srt_url": preset_in.srt_url,
        "description": preset_in.description,
        "tags": preset_in.tags,
    }


@router.get("/presets", summary="List saved stream presets")
async def list_presets(
    session: Session = Depends(get_session),
    _user: User = Depends(get_current_active_user),
) -> list[dict[str, Any]]:
    """Return all saved stream presets ordered by name."""
    presets = session.exec(select(StreamPreset).order_by(StreamPreset.name)).all()
    return [
        {
            "id": p.id,
            "name": p.name,
            "srt_url": p.srt_url,
            "description": p.description,
            "tags": p.tags,
        }
        for p in presets
    ]


@router.delete("/presets/{preset_id}", status_code=status.HTTP_200_OK, summary="Delete a preset")
async def delete_preset(
    preset_id: int,
    session: Session = Depends(get_session),
    _user: User = Depends(get_current_active_user),
) -> None:
    """Permanently remove a stream preset from the database."""
    preset = session.get(StreamPreset, preset_id)
    if preset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Preset {preset_id} not found",
        )
    session.delete(preset)
    session.commit()


# ---------------------------------------------------------------------------
# Single stream detail & preview — after /presets to avoid route shadowing
# ---------------------------------------------------------------------------


@router.get("/{path_name}", summary="Single stream detail with connections")
async def get_stream(
    path_name: str,
    request: Request,
    _user: User = Depends(get_current_active_user),
    client: MediaMTXClient = Depends(get_client),
) -> dict[str, Any]:
    """
    Return detail for a single MediaMTX path including all active
    connections, grouped by protocol.
    """
    try:
        raw = await client.get_path(path_name)
    except MediaMTXError as exc:
        if exc.status_code == 404:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Stream '{path_name}' not found",
            )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"MediaMTX error: {exc.detail}",
        )

    try:
        connections = await client.get_connections()
    except MediaMTXError as exc:
        logger.warning("Could not fetch connections: %s", exc)
        connections = {}

    filtered_connections: dict[str, list[dict]] = {}
    for proto, conns in connections.items():
        path_conns = [c for c in conns if c.get("path") == path_name]
        if path_conns:
            filtered_connections[proto] = path_conns

    info = _mediamtx_to_stream_info(raw)
    info["connections"] = filtered_connections
    info["preview_urls"] = _preview_urls(path_name, request)
    return info


@router.get("/{path_name}/preview-url", summary="Playback URLs for a stream")
async def stream_preview_url(
    path_name: str,
    request: Request,
    _user: User = Depends(get_current_active_user),
) -> dict[str, str]:
    """
    Return the WebRTC WHEP, HLS, and SRT reader URLs for a given stream path.

    WebRTC: http://{SERVER_IP}:8889/{path}/whep
    HLS:    http://{SERVER_IP}:8888/{path}/index.m3u8
    SRT:    srt://{SERVER_IP}:{SRT_PORT}?streamid=read:{path}
    """
    return _preview_urls(path_name, request)


# ---------------------------------------------------------------------------
# Recording control
# ---------------------------------------------------------------------------


@router.post("/{path_name}/start-recording", summary="Start recording a stream")
async def start_recording(
    path_name: str,
    session: Session = Depends(get_session),
    _user: User = Depends(get_current_active_user),
    client: MediaMTXClient = Depends(get_client),
    _rl: None = Depends(_recording_rate_limit),
) -> dict[str, Any]:
    """
    Instruct the recorder service to begin capturing the given stream.
    Creates a Recording DB entry with status=recording and calls
    recorder.start_recording().
    """
    try:
        await client.get_path(path_name)
    except MediaMTXError as exc:
        if exc.status_code == 404:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Stream '{path_name}' not found in MediaMTX",
            )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"MediaMTX error: {exc.detail}",
        )

    active = session.exec(
        select(Recording).where(
            Recording.stream_path == path_name,
            Recording.status == RecordingStatus.recording,
        )
    ).first()
    if active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Recording already active for stream '{path_name}' (id={active.id})",
        )

    try:
        from ..services.recorder import start_recording as _start  # lazy import

        recording = await _start(session, path_name)
    except Exception as exc:
        logger.exception("Failed to start recording for %s", path_name)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Could not start recording: {exc}",
        )

    return {
        "recording_id": recording.id,
        "stream_path": recording.stream_path,
        "filename": recording.filename,
        "started_at": recording.started_at,
        "status": recording.status,
    }


@router.post("/{path_name}/stop-recording", summary="Stop recording a stream")
async def stop_recording(
    path_name: str,
    session: Session = Depends(get_session),
    _user: User = Depends(get_current_active_user),
    _rl: None = Depends(_recording_rate_limit),
) -> dict[str, Any]:
    """
    Stop an active recording for the given stream path and finalise the
    Recording DB entry (status=complete, ended_at=now).
    """
    active = session.exec(
        select(Recording).where(
            Recording.stream_path == path_name,
            Recording.status == RecordingStatus.recording,
        )
    ).first()
    if active is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No active recording found for stream '{path_name}'",
        )

    try:
        from ..services.recorder import stop_recording as _stop  # lazy import

        recording = await _stop(session, active.id)
    except Exception as exc:
        logger.exception("Failed to stop recording %s", active.id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Could not stop recording: {exc}",
        )

    return {
        "recording_id": recording.id,
        "stream_path": recording.stream_path,
        "filename": recording.filename,
        "started_at": recording.started_at,
        "ended_at": recording.ended_at,
        "duration_seconds": recording.duration_seconds,
        "size_bytes": recording.size_bytes,
        "status": recording.status,
    }
