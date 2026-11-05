from fastmcp import FastMCP
from agent.database import SumoMemoryDB
import json

# Initialize the MCP Server
mcp = FastMCP("SumoMemory")
db = SumoMemoryDB()

@mcp.tool()
def save_simulation_memory(goal: str, workspace_path: str, kpi: dict, traffic_od_summary: str = None, key_findings: str = ""):
    """
    Saves the result of a simulation run to the long-term database.
    Call this when a simulation converges or finishes.
    
    Args:
        goal: The original user prompt or goal (e.g. "Optimize Manhattan traffic").
        workspace_path: Path to the artifacts.
        kpi: The final Key Performance Indicators (mean_speed, etc.).
        traffic_od_summary: Optional JSON string or summary of Origin-Destination data used.
        key_findings: A text summary of what worked or didn't work.
    """
    # 1. Save the Run
    run_id = db.save_run(goal, workspace_path, kpi)
    
    # 2. Save Traffic OD context if provided
    if traffic_od_summary:
        try:
            # Try to parse as JSON if possible, otherwise save as string
            od_data = json.loads(traffic_od_summary)
        except:
            od_data = {"raw_summary": traffic_od_summary}
            
        db.save_context_data(run_id, "traffic_od", od_data, description="Traffic Origin-Destination Data")

    # 3. Save Findings
    if key_findings:
        db.save_context_data(run_id, "findings", key_findings, description="Agent observations")

    return {"status": "success", "run_id": run_id, "message": "Memory saved."}

@mcp.tool()
def query_history(query: str):
    """
    Search the database for past simulation runs matching a query.
    Useful to find previous traffic patterns, OD data, or successful strategies.
    
    Args:
        query: Keywords to search for (e.g. "Manhattan", "Congestion", "Roundabout").
    """
    runs = db.search_runs(query)
    if not runs:
        return f"No past runs found matching '{query}'."
    
    # Format a nice summary for the LLM
    summary = []
    for r in runs:
        kpi_str = r['final_kpi']
        summary.append(f"[ID: {r['id']}] Goal: {r['goal']} | KPI: {kpi_str}")
    
    return "\n".join(summary)

@mcp.tool()
def get_run_details(run_id: int):
    """
    Retrieve detailed data (Traffic OD, artifacts paths) for a specific run ID.
    Use this after finding a run ID via 'query_history'.
    """
    data_items = db.get_context_data(run_id)
    if not data_items:
        return "No detailed context data found for this run."
    
    return data_items

if __name__ == "__main__":
    mcp.run(show_banner=False)
