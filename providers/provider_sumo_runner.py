# providers/provider_sumo_runner.py
import os, sys, subprocess, shutil, logging, xml.etree.ElementTree as ET
from typing import Dict, Any
from fastmcp import FastMCP
from exceptiongroup import ExceptionGroup

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from agent.traci_process import TraCIProcessController

logging.basicConfig(stream=sys.stderr, level=logging.INFO)
mcp = FastMCP("sumo-runner")


def _has_gui() -> bool:
    return bool(shutil.which("sumo-gui"))


def _select_sumo_binary(gui: bool = False) -> str:
    if gui and _has_gui():
        return "sumo-gui"
    return "sumo"


def _remove_if_exists(path: str):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except Exception as e:
        logging.warning("Failed to remove %s: %s", path, e)


def _tripinfo_from_cfg(cfg_abs: str) -> str | None:
    try:
        root = ET.parse(cfg_abs).getroot()
        report = root.find("report")
        if report is not None:
            # SUMO's tripinfo-output is under <report>.
            for child in report:
                if child.tag == "tripinfo-output":
                    return os.path.abspath(child.get("value", "").strip())
        # Compatible variant: <tripinfo-output value="..."/>
        el = root.find(".//tripinfo-output")
        if el is not None:
            return os.path.abspath(el.get("value", "").strip())
    except Exception as e:
        logging.warning("parse cfg failed: %s", e)
    return None


@mcp.tool()
def run(
    cfg_path: str,
    gui: bool = False,
    step_limit: int = 1800,
    outputs: list[str] | None = None,
    event_specs: list[dict] | None = None,
) -> Dict[str, Any]:
    """
    Before each run:
      1) Parse cfg, find the tripinfo output path, and delete it if it exists
      2) Delete the previous sumo.run.log
      3) Run sumo/sumo-gui from the cfg directory
    """
    cfg_abs = os.path.abspath(cfg_path)
    cfg_dir = os.path.dirname(cfg_abs)
    cfg_name = os.path.basename(cfg_abs)

    # 1) Delete tripinfo.
    tripinfo = _tripinfo_from_cfg(cfg_abs)
    if tripinfo:
        _remove_if_exists(tripinfo)

    # 2) Delete the old log.
    log_path = os.path.join(cfg_dir, "sumo.run.log")
    _remove_if_exists(log_path)

    if event_specs:
        logging.info("running with TraCI event injection: cfg=%s events=%s", cfg_abs, len(event_specs))
        controller = TraCIProcessController(cfg_abs, gui=gui and _has_gui())
        result = controller.run(step_limit=step_limit, event_specs=event_specs)
        result["artifacts"]["log"] = log_path
        result["used_gui"] = bool(gui and _has_gui())
        with open(log_path, "w", encoding="utf-8") as logf:
            logf.write("TraCI-controlled run completed.\n")
            for event_result in result.get("event_results", []):
                logf.write(f"{event_result}\n")
        return result

    # 3) Choose the binary and run it, redirecting stdout to a file
    # to avoid polluting MCP stdout.
    bin_ = _select_sumo_binary(gui=gui)
    cmd = [bin_, "-c", cfg_name, "--quit-on-end"]
    logging.info("running: %s (cwd=%s)", " ".join(cmd), cfg_dir)

    with open(log_path, "w", encoding="utf-8") as logf:
        subprocess.run(
            cmd,
            check=True,
            cwd=cfg_dir,
            stdout=logf,
            stderr=logf,
            stdin=subprocess.DEVNULL,  # avoid inheriting the MCP JSON-RPC pipe on Windows
            env=os.environ.copy(),
        )

    return {
        "artifacts": {"cfg": cfg_abs, "log": log_path, "tripinfo": tripinfo},
        "used_gui": (bin_ == "sumo-gui"),
    }

def _flatten_exceptiongroup(e: BaseException) -> list[BaseException]:
    """Collect all leaf exceptions from an ExceptionGroup (py3.11 backport style)."""
    leaves: list[BaseException] = []

    def collect(ex: BaseException):
        if isinstance(ex, ExceptionGroup):
            for sub in ex.exceptions:
                collect(sub)
        else:
            leaves.append(ex)

    collect(e)
    return leaves

if __name__ == "__main__":
    try:
        mcp.run(show_banner=False)
    except ExceptionGroup as eg:
        leaves = _flatten_exceptiongroup(eg)
        # If every sub-exception is BrokenPipeError, the client closed the pipe.
        if leaves and all(isinstance(x, BrokenPipeError) for x in leaves):
            logging.warning("Client disconnected (BrokenPipe). Exiting cleanly.")
            sys.exit(0)
        # Otherwise, re-raise so real bugs stay visible.
        raise
    except BrokenPipeError:
        logging.warning("Client disconnected (BrokenPipe). Exiting cleanly.")
        sys.exit(0)
    except KeyboardInterrupt:
        logging.info("Interrupted by user. Exiting cleanly.")
        sys.exit(0)
