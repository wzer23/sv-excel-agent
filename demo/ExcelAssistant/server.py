"""Backend API server for Excel Assistant chat with AI agent."""

import asyncio
import logging
import os
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, UploadFile, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
import uvicorn

import dotenv

dotenv.load_dotenv()

from excel_mcp.excel_server import mcp
from excel_agent.agent_runner import ExcelAgentRunner, TaskInput
from excel_agent.config import ExperimentConfig

logger = logging.getLogger("excel_assistant.server")

# ---------------------------------------------------------------------------
# Configuration (env-driven)
# ---------------------------------------------------------------------------

DEFAULT_MODEL = "google-vertex:gemini-2.5-flash"


def _resolve_data_dir() -> Path:
    """Resolve the runtime data directory for uploads and outputs."""
    raw = os.getenv("EXCEL_ASSISTANT_DATA_DIR")
    if raw:
        return Path(raw).expanduser().resolve()
    return Path(__file__).parent.resolve()


def _parse_origins(raw: Optional[str]) -> list[str]:
    """Parse a comma-separated list of allowed origins.

    Empty/unset -> wildcard (dev convenience). A single ``*`` token is
    preserved as wildcard. Any other value disables wildcard and must list
    each exact origin.
    """
    if not raw:
        return ["*"]
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        return ["*"]
    return parts


FRONTEND_ORIGINS = _parse_origins(os.getenv("FRONTEND_ORIGIN"))
ALLOW_CREDENTIALS = FRONTEND_ORIGINS != ["*"]

DATA_DIR = _resolve_data_dir()
UPLOAD_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_DIR / "outputs"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "25"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024

CLEANUP_MAX_AGE_SECONDS = int(os.getenv("CLEANUP_MAX_AGE_SECONDS", "3600"))


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(title="Excel Assistant API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=FRONTEND_ORIGINS,
    allow_credentials=ALLOW_CREDENTIALS,
    allow_methods=["*"],
    allow_headers=["*"],
)

# MCP server configuration
MCP_SERVER_HOST = "127.0.0.1"
MCP_SERVER_PORT = 8765
MCP_SERVER_URL = f"http://{MCP_SERVER_HOST}:{MCP_SERVER_PORT}/sse"

# Global state for MCP server task
mcp_server_task: Optional[asyncio.Task] = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cleanup_stale_files(max_age_seconds: int = CLEANUP_MAX_AGE_SECONDS) -> None:
    """Delete files in uploads/outputs older than ``max_age_seconds``.

    Best-effort: any individual error is logged and skipped so this can be
    called opportunistically without breaking request handling.
    """
    if max_age_seconds <= 0:
        return
    now = time.time()
    for directory in (UPLOAD_DIR, OUTPUT_DIR):
        try:
            for path in directory.iterdir():
                if not path.is_file():
                    continue
                try:
                    age = now - path.stat().st_mtime
                except OSError:
                    continue
                if age > max_age_seconds:
                    try:
                        path.unlink()
                    except OSError as exc:
                        logger.warning("Could not remove stale file %s: %s", path, exc)
        except FileNotFoundError:
            continue


async def ensure_mcp_server_running():
    """Ensure the MCP server is running."""
    global mcp_server_task
    if mcp_server_task is None or mcp_server_task.done():
        mcp_server_task = asyncio.create_task(
            mcp.run_sse_async(
                host=MCP_SERVER_HOST, port=MCP_SERVER_PORT, log_level="warning"
            )
        )
        await asyncio.sleep(1)  # Wait for server to start


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage the MCP server lifecycle."""
    # Startup
    await ensure_mcp_server_running()
    _cleanup_stale_files()
    yield
    # Shutdown
    global mcp_server_task
    if mcp_server_task:
        mcp_server_task.cancel()
        try:
            await mcp_server_task
        except asyncio.CancelledError:
            pass


app.router.lifespan_context = lifespan


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.post("/api/chat")
async def chat(
    message: str = Form(...),
    file: UploadFile = File(...),
    history: str = Form(default="[]"),
):
    """
    Process a chat message with the Excel agent.

    Args:
        message: The user's instruction/message
        file: The current Excel file to operate on
        history: JSON string of chat history (for context, currently unused in agent)

    Returns:
        JSON with agent response and path to download the modified file
    """
    await ensure_mcp_server_running()

    # Opportunistic cleanup before allocating new work.
    _cleanup_stale_files()

    # Generate unique session ID
    session_id = f"chat_{uuid.uuid4().hex[:8]}"

    # Save uploaded file
    input_path = UPLOAD_DIR / f"{session_id}_input.xlsx"
    output_path = OUTPUT_DIR / f"{session_id}_output.xlsx"

    try:
        # Stream and validate size to avoid OOM on huge uploads.
        size = 0
        chunk_size = 1024 * 1024
        with open(input_path, "wb") as out_fp:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    out_fp.close()
                    if input_path.exists():
                        input_path.unlink()
                    raise HTTPException(
                        status_code=413,
                        detail=f"Upload exceeds limit of {MAX_UPLOAD_MB} MB",
                    )
                out_fp.write(chunk)

        # Copy input to output (agent will modify the output)
        shutil.copy(input_path, output_path)

        # Model to use - configurable via environment variable. Default to
        # Vertex AI Gemini Flash so production never hits an empty config.
        model_string = os.getenv("EXCEL_ASSISTANT_MODEL") or DEFAULT_MODEL

        # Create config and runner
        config = ExperimentConfig(model=model_string)
        runner = ExcelAgentRunner(
            config=config,
            mcp_server_url=MCP_SERVER_URL,
        )

        # Create task input
        task_input = TaskInput(
            instruction=message,
            input_file=str(input_path),
            output_file=str(output_path),
        )

        # Run the agent
        agent_response = await runner.run_excel_agent(task_input)

        # Check for errors
        if agent_response.startswith("error:") or agent_response.startswith(
            "Session init failed"
        ):
            return JSONResponse(
                {
                    "success": False,
                    "error": agent_response,
                },
                status_code=500,
            )

        return JSONResponse(
            {
                "success": True,
                "response": agent_response,
                "output_file": f"/api/download/{session_id}",
                "session_id": session_id,
            }
        )

    except HTTPException:
        raise
    except asyncio.TimeoutError:
        return JSONResponse(
            {
                "success": False,
                "error": "Agent timed out after 120 seconds",
            },
            status_code=504,
        )
    except Exception as e:
        logger.exception("Chat handler failed")
        return JSONResponse(
            {
                "success": False,
                "error": str(e),
            },
            status_code=500,
        )
    finally:
        # Clean up input file
        if input_path.exists():
            try:
                input_path.unlink()
            except OSError:
                pass
        # Sweep stale outputs after completing the request as well.
        _cleanup_stale_files()


@app.get("/api/download/{session_id}")
async def download_output(session_id: str):
    """Download the modified Excel file."""
    # Guard against path traversal in session_id.
    if "/" in session_id or ".." in session_id:
        raise HTTPException(status_code=400, detail="Invalid session id")

    output_path = OUTPUT_DIR / f"{session_id}_output.xlsx"

    if not output_path.exists():
        raise HTTPException(status_code=404, detail="Output file not found")

    return FileResponse(
        output_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="output.xlsx",
    )


@app.delete("/api/cleanup/{session_id}")
async def cleanup(session_id: str):
    """Clean up output files for a session."""
    if "/" in session_id or ".." in session_id:
        raise HTTPException(status_code=400, detail="Invalid session id")
    output_path = OUTPUT_DIR / f"{session_id}_output.xlsx"
    if output_path.exists():
        output_path.unlink()
    return {"status": "cleaned"}


@app.get("/api/health")
async def health():
    """Health check endpoint."""
    return {"status": "ok"}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
