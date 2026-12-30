"""COM STA Worker Bridge package for Autodesk Inventor 2025."""

from __future__ import annotations

from inventor_mcp.bridge.client import BridgeClient, BridgeError
from inventor_mcp.bridge.protocol import (
    BridgeAction,
    BridgeRequest,
    BridgeResponse,
    decode_frame,
    encode_frame,
)

__all__ = [
    "BridgeAction",
    "BridgeClient",
    "BridgeError",
    "BridgeRequest",
    "BridgeResponse",
    "decode_frame",
    "encode_frame",
]
