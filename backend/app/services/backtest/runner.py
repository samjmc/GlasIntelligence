"""Run one backtest case through the normal pipeline, calling the services directly.

Same steps and services as the web flow, without HTTP or auth:
research (SearchResearchAgent, with as-of search) -> project + ontology (as
POST /api/graph/ontology/generate) -> graph build (as POST /api/graph/build) ->
create + prepare simulation -> run -> report (ReportAgent). The project is owned by
``owner_user_id``, so the report opens in the app for that user. No credits are taken.

Only runs where the full stack is up (Neo4j, OASIS), i.e. inside the app container.
Heavy imports stay inside the functions, so the rest of the package works without it.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime
from typing import Any

from ...config import Config
from ...utils.logger import get_logger
from .as_of_search import AsOfTavilyClient
from .cases import BacktestCase, as_of_text, build_requirement
from .matcher import report_estimates

logger = get_logger("glas.backtest.runner")

POLL_SECONDS = 10
MAX_RUN_SECONDS = 2 * 3600
DOSSIER_FILENAME = "deep_research_dossier.md"


# ---------------------------------------------------------------- results file


def load_results(path: str) -> dict[str, Any]:
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            data: dict[str, Any] = json.load(f)
        return data
    return {"cases": {}, "baseline": {}, "matches": {}}


def save_results(path: str, results: dict[str, Any]) -> None:
    """Write via a temp file, so a crash mid-write never leaves a half file."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------- pipeline steps


def research_context(case: BacktestCase) -> str:
    return (
        f"Research cut-off: {as_of_text(case.as_of)}. Every search result above is dated on or before this "
        "date. Write the briefing as of that date: do not describe, predict as fact, or hint at later events."
    )


def run_research(case: BacktestCase, requirement: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The web flow's default research agent, with search limited to sources dated on or before as_of.

    No fallback to other agents: OpenAI deep research cannot be date-limited, and a
    training-knowledge-only briefing would not be a fair test of the product.
    """
    from ..search_research_agent import SearchResearchAgent

    if not Config.TAVILY_API_KEY:
        raise RuntimeError("TAVILY_API_KEY is not set; as-of research needs it")
    search = AsOfTavilyClient(Config.TAVILY_API_KEY, case.as_of)
    dossier = SearchResearchAgent(search_client=search).run(requirement, context=research_context(case))
    stats = search.stats()
    stats["sources"] = [{"url": s.get("url"), "published": s.get("published")} for s in dossier.get("sources", [])]
    return dossier, stats


def create_project(case: BacktestCase, requirement: str, dossier: dict[str, Any], owner_user_id: str) -> Any:
    """As POST /api/graph/ontology/generate with the dossier as the one uploaded document."""
    from ...models.project import ProjectManager, ProjectStatus
    from ..context_enricher import get_context_enricher
    from ..ontology_generator import OntologyGenerator
    from ..text_processor import TextProcessor

    # Any: the API stores the file size as an int although Project.files is typed dict[str, str].
    project: Any = ProjectManager.create_project(name=f"Backtest: {case.title}", user_id=owner_user_id)
    project.simulation_requirement = requirement
    project.knowledge_as_of = case.as_of.isoformat()

    project_dir = ProjectManager._get_project_dir(project.project_id)
    os.makedirs(project_dir, exist_ok=True)
    dossier_path = os.path.join(project_dir, "research_dossier.json")
    with open(dossier_path, "w", encoding="utf-8") as f:
        json.dump(dossier, f, ensure_ascii=False, indent=2)
    project.research_dossier_path = dossier_path

    summary_md = dossier.get("summary_md") or ""
    text = TextProcessor.preprocess_text(summary_md)
    all_text = f"\n\n=== {DOSSIER_FILENAME} ===\n{text}"
    project.files.append({"filename": DOSSIER_FILENAME, "size": len(summary_md.encode("utf-8"))})
    project.total_text_length = len(all_text)
    ProjectManager.save_extracted_text(project.project_id, all_text)

    ontology = OntologyGenerator().generate(document_texts=[text], simulation_requirement=requirement)
    project.ontology = {
        "entity_types": ontology.get("entity_types", []),
        "edge_types": ontology.get("edge_types", []),
    }
    project.entity_inventory = ontology.get("entity_inventory", [])
    project.analysis_summary = ontology.get("analysis_summary", "")
    project.status = ProjectStatus.ONTOLOGY_GENERATED
    get_context_enricher().refresh(project)
    ProjectManager.save_project(project)
    return project


def build_graph(project: Any) -> str:
    """As POST /api/graph/build: chunk, add, wait, enrich when small, snapshot."""
    from ...models.project import ProjectManager, ProjectStatus
    from ...utils.llm_client import LLMClient
    from ..graph_builder import GraphBuilderService
    from ..graph_enrichment_service import GraphEnrichmentService
    from ..graph_snapshot_cache import write_snapshot
    from ..graph_store import graph_store_available, graph_store_unavailable_reason
    from ..text_processor import TextProcessor

    if not graph_store_available():
        raise RuntimeError(f"graph store unavailable: {graph_store_unavailable_reason()}")
    text = ProjectManager.get_extracted_text(project.project_id) or ""
    project.chunk_size = project.chunk_size or Config.DEFAULT_CHUNK_SIZE
    project.chunk_overlap = project.chunk_overlap or Config.DEFAULT_CHUNK_OVERLAP
    project.target_entities = project.target_entities or Config.DEFAULT_TARGET_ENTITIES
    project.status = ProjectStatus.GRAPH_BUILDING
    ProjectManager.save_project(project)

    builder = GraphBuilderService()
    size, overlap = builder.store.preferred_chunking() or (project.chunk_size, project.chunk_overlap)
    chunks = TextProcessor.split_text(text, chunk_size=size, overlap=overlap)
    graph_id = builder.create_graph(name=project.name)
    project.graph_id = graph_id
    ProjectManager.save_project(project)
    builder.set_ontology(graph_id, project.ontology)
    episodes = builder.add_text_batches(graph_id, chunks, batch_size=3, progress_callback=lambda *_: None)
    builder._wait_for_episodes(episodes, lambda *_: None)
    graph_data = builder.get_graph_data(graph_id)

    if graph_data.get("node_count", 0) < project.target_entities and project.entity_inventory:
        try:
            GraphEnrichmentService(store=builder.store, llm_client=LLMClient()).enrich_graph(
                graph_id=graph_id,
                source_text=text,
                entity_inventory=project.entity_inventory,
                target_entities=project.target_entities,
                max_rounds=Config.MAX_ENRICHMENT_ROUNDS,
                progress_callback=lambda *_: None,
            )
            graph_data = builder.get_graph_data(graph_id)
        except Exception as e:  # non-fatal, as in the API
            logger.warning("graph enrichment failed (non-fatal): %s", e)

    project.status = ProjectStatus.GRAPH_COMPLETED
    ProjectManager.save_project(project)
    write_snapshot(graph_id, graph_data)
    logger.info("graph %s: %s nodes, %s edges", graph_id, graph_data.get("node_count"), graph_data.get("edge_count"))
    return graph_id


def run_simulation(project: Any, graph_id: str, user_plan: str, max_rounds: int | None) -> str:
    """Create, prepare (as POST /api/simulation/prepare) and run (as POST /api/simulation/start) to the end."""
    from ...models.project import ProjectManager
    from ..simulation_manager import SimulationManager, SimulationStatus
    from ..simulation_runner import SimulationRunner

    manager = SimulationManager()
    state = manager.create_simulation(project_id=project.project_id, graph_id=graph_id)
    simulation_id = state.simulation_id
    state = manager.prepare_simulation(
        simulation_id=simulation_id,
        simulation_requirement=project.simulation_requirement or "",
        document_text=ProjectManager.get_extracted_text(project.project_id) or "",
        use_llm_for_profiles=True,
        parallel_profile_count=5,
        user_plan=user_plan,
    )
    if state.status != SimulationStatus.READY:
        raise RuntimeError(f"simulation {simulation_id} not ready after prepare: {state.status.value} {state.error}")

    SimulationRunner.start_simulation(
        # 0 means "the plan's cap" to start_simulation, the same as leaving max_rounds out.
        simulation_id=simulation_id,
        max_rounds=max_rounds or 0,
        enable_graph_memory_update=False,
        user_plan=user_plan,
    )
    state.status = SimulationStatus.RUNNING
    manager._save_simulation_state(state)

    waited = 0
    final = "timeout"
    while waited < MAX_RUN_SECONDS:
        run_state = SimulationRunner.get_run_state(simulation_id)
        if run_state and run_state.runner_status.value in ("completed", "failed", "stopped"):
            final = run_state.runner_status.value
            break
        time.sleep(POLL_SECONDS)
        waited += POLL_SECONDS

    state.status = SimulationStatus.COMPLETED if final == "completed" else SimulationStatus.FAILED
    if final != "completed":
        state.error = f"Simulation {final}"
    manager._save_simulation_state(state)
    if final != "completed":
        raise RuntimeError(f"simulation {simulation_id} ended with status {final}")
    return simulation_id


def generate_report(project: Any, graph_id: str, simulation_id: str) -> tuple[str, dict[str, Any] | None]:
    """As POST /api/report/generate (graph memory is off, so there is nothing to drain)."""
    from ..report_agent import ReportAgent, ReportManager, ReportStatus

    report_id = f"report_{uuid.uuid4().hex[:12]}"
    agent = ReportAgent(
        graph_id=graph_id,
        simulation_id=simulation_id,
        simulation_requirement=project.simulation_requirement or "",
        project_id=project.project_id,
    )
    report = agent.generate_report(report_id=report_id)
    ReportManager.save_report(report)
    if report.status != ReportStatus.COMPLETED:
        raise RuntimeError(f"report {report_id} failed: {report.error}")
    return report_id, ReportManager.load_payload_v1(report_id)


def run_case(case: BacktestCase, owner_user_id: str, user_plan: str, max_rounds: int | None) -> dict[str, Any]:
    """Run the whole pipeline for one case. Never raises: failures come back as status "failed"."""
    requirement = build_requirement(case)
    row: dict[str, Any] = {
        "case_id": case.id,
        "as_of": case.as_of.isoformat(),
        "status": "running",
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "requirement": requirement,
        "seconds": {},
    }
    step = "research"
    try:
        t0 = time.monotonic()
        dossier, row["research"] = run_research(case, requirement)
        row["seconds"]["research"] = round(time.monotonic() - t0)

        step = "ontology"
        t0 = time.monotonic()
        project = create_project(case, requirement, dossier, owner_user_id)
        row["project_id"] = project.project_id
        row["seconds"]["ontology"] = round(time.monotonic() - t0)

        step = "graph"
        t0 = time.monotonic()
        graph_id = build_graph(project)
        row["graph_id"] = graph_id
        row["seconds"]["graph"] = round(time.monotonic() - t0)

        step = "simulation"
        t0 = time.monotonic()
        simulation_id = run_simulation(project, graph_id, user_plan, max_rounds)
        row["simulation_id"] = simulation_id
        row["seconds"]["simulation"] = round(time.monotonic() - t0)

        step = "report"
        t0 = time.monotonic()
        report_id, payload = generate_report(project, graph_id, simulation_id)
        row["report_id"] = report_id
        row["seconds"]["report"] = round(time.monotonic() - t0)

        row["estimates"] = report_estimates(payload)
        row["status"] = "completed" if row["estimates"] else "no_estimates"
    except Exception as e:
        logger.exception("[%s] backtest failed at %s", case.id, step)
        row["status"] = "failed"
        row["error"] = f"{step}: {type(e).__name__}: {e}"
    row["finished_at"] = datetime.now().isoformat(timespec="seconds")
    return row
