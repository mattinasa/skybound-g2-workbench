import sqlite3
import json
import time
from typing import List, Dict, Any, Optional
from dataclasses import asdict

DB_PATH = "chatsumo_memory.db"

def init_db():
    """Initialize the database tables if they don't exist."""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    
    # Table: Runs (Stores the high-level session info)
    c.execute('''CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL,
                    goal TEXT,
                    final_kpi JSON,
                    workspace_path TEXT
                )''')

    # Table: ContextData (Stores specific data like OD matrices, Net paths, etc.)
    # We use a flexible 'data_json' column so you can store OD lists, config dicts, etc.
    c.execute('''CREATE TABLE IF NOT EXISTS context_data (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER,
                    data_type TEXT,  -- e.g., "traffic_od", "network_stats", "route_file"
                    description TEXT,
                    data_json TEXT,  -- The actual payload
                    FOREIGN KEY(run_id) REFERENCES runs(id)
                )''')
    
    conn.commit()
    conn.close()

class SumoMemoryDB:
    def __init__(self, db_path=DB_PATH):
        self.db_path = db_path
        init_db()

    def _get_conn(self):
        return sqlite3.connect(self.db_path)

    def save_run(self, goal: str, workspace: str, kpi: Optional[Dict] = None) -> int:
        """Records a simulation run and returns the run_id."""
        conn = self._get_conn()
        c = conn.cursor()
        c.execute("INSERT INTO runs (timestamp, goal, workspace_path, final_kpi) VALUES (?, ?, ?, ?)",
                  (time.time(), goal, workspace, json.dumps(kpi or {})))
        run_id = c.lastrowid
        conn.commit()
        conn.close()
        return run_id

    def save_context_data(self, run_id: int, data_type: str, data: Any, description: str = ""):
        """Saves structured data (like OD matrices) linked to a run."""
        conn = self._get_conn()
        c = conn.cursor()
        c.execute("INSERT INTO context_data (run_id, data_type, description, data_json) VALUES (?, ?, ?, ?)",
                  (run_id, data_type, description, json.dumps(data)))
        conn.commit()
        conn.close()

    def search_runs(self, keyword: str, limit: int = 5) -> List[Dict]:
        """Finds past runs that match a keyword in the goal."""
        conn = self._get_conn()
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        query = f"%{keyword}%"
        c.execute("SELECT * FROM runs WHERE goal LIKE ? ORDER BY timestamp DESC LIMIT ?", (query, limit))
        rows = c.fetchall()
        conn.close()
        return [dict(row) for row in rows]

    def get_context_data(self, run_id: int, data_type: Optional[str] = None) -> List[Dict]:
        """Retrieves specific data (like OD) for a run."""
        conn = self._get_conn()
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        if data_type:
            c.execute("SELECT * FROM context_data WHERE run_id = ? AND data_type = ?", (run_id, data_type))
        else:
            c.execute("SELECT * FROM context_data WHERE run_id = ?", (run_id,))
        
        results = []
        for row in c.fetchall():
            d = dict(row)
            try:
                d['data_json'] = json.loads(d['data_json'])
            except:
                pass
            results.append(d)
        conn.close()
        return results