"""Convenience entrypoint for running the FastAPI app via uvicorn."""
from __future__ import annotations

import uvicorn


if __name__ == "__main__":
    uvicorn.run(
        "app:create_app",
        factory=True,
        host="127.0.0.1",
        port=8000,
        reload=False,
    )
