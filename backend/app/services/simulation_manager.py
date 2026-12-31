"""
OASIS simulation manager
Manages Twitter and Reddit dual-platform parallel simulation
Uses preset scripts + LLM for intelligent config parameter generation
"""

import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from ..config import Config
from ..utils.llm_client import LLMClient
from ..utils.logger import get_logger
from .oasis_profile_generator import OasisProfileGenerator
from .ontology_generator import is_agent_entity_type
from .simulation_config_generator import SimulationConfigGenerator
from .zep_entity_reader import EntityNode, FilteredEntities, ZepEntityReader

logger = get_logger("glas.simulation")

# The agents' entities in agent order (item i = agent i), as the config generator reads them. Saved after
# profile generation, so real people's names are already replaced. A later bundle scenario reuses the cast
# from these and the profiles (see SimulationManager._reuse_agents).
AGENT_ENTITIES_FILE = "agent_entities.json"


def cap_agents(filtered: FilteredEntities, max_agents: int) -> None:
    """Keep the plan's number of agents, preferring the best-connected entities in the graph."""
    if len(filtered.entities) <= max_agents:
        return
    logger.info(f"Capping agents: {len(filtered.entities)} -> {max_agents}")
    filtered.entities = sorted(filtered.entities, key=lambda e: len(e.related_edges), reverse=True)[:max_agents]
    filtered.filtered_count = max_agents


def drop_non_actor_entities(filtered: FilteredEntities) -> None:
    """Keep only entities that can act. Things (precedents, programmes, products, policies) stay graph
    context, never agents. Also covers graphs whose ontology was built before such types were dropped."""
    actors = [e for e in filtered.entities if is_agent_entity_type(e.get_entity_type() or "")]
    if len(actors) == len(filtered.entities):
        return
    logger.info(f"Dropping {len(filtered.entities) - len(actors)} non-actor entities from agents")
    _keep_entities(filtered, actors)


def _is_dir_name(value: Any) -> bool:
    # Joined onto a path, so letters, digits, "_" and "-" only (simulation ids are sim_<hex>).
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value) is not None


def _read_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _keep_entities(filtered: FilteredEntities, kept: list) -> None:
    filtered.entities = kept
    filtered.filtered_count = len(kept)
    filtered.entity_types = {t for t in (e.get_entity_type() for e in kept) if t}


class AgentCategory(str, Enum):
    """What an entity is, for deciding whether it can be an agent in this scenario."""

    MARKET_ACTOR = "market_actor"  # company or brand active in the scenario's market or country
    PUBLIC_BODY = "public_body"  # regulator, government department, public agency of that country (or the EU)
    CIVIL_SOCIETY = "civil_society"  # NGO, consumer group, trade association, union
    MEDIA = "media"  # news outlet or broadcaster that would report on the scenario
    PUBLIC = "public"  # consumers, the public, a community
    PERSON_ROLE = "person_role"  # an individual or role (e.g. "a fintech CEO")
    SOURCE_OR_PLATFORM = "source_or_platform"  # an article, thread, post, video, document or website used as a
    # source, or a platform/reference site (YouTube, Wikipedia, LinkedIn, research publishers)
    NOT_IN_MARKET = "not_in_market"  # organisation not active in this market or country (foreign analogue, foreign
    # brand, parent group, back-end supplier with no public role)
    THING = "thing"  # rule, law, policy, product, plan, programme, event or place
    HISTORICAL = "historical"  # no longer exists or trades there (merged, closed, renamed away)
    UNCLEAR = "unclear"  # cannot tell what it is from the name, summary and facts


DROP_CATEGORIES = {
    AgentCategory.SOURCE_OR_PLATFORM,
    AgentCategory.NOT_IN_MARKET,
    AgentCategory.THING,
    AgentCategory.HISTORICAL,
    AgentCategory.UNCLEAR,
}
FACTS_PER_ENTITY = 3

AGENT_RELEVANCE_PROMPT = """You classify the entities found for a simulation of this scenario:

{requirement}

Give EVERY entity exactly one category:
- market_actor: a company or brand active in the scenario's market or country.
- public_body: a regulator, government department or public agency of that country (or the EU), even if minor.
- civil_society: an NGO, consumer group, trade association or union.
- media: a news outlet or broadcaster that would report on the scenario.
- public: consumers, the public or a community.
- person_role: an individual or a role.
- source_or_platform: a specific article, forum thread, post, video, document or website that is only a source, or a
  platform or reference site (YouTube, Facebook, LinkedIn, Wikipedia, market-research publishers).
- not_in_market: an organisation NOT active in this market or country (a foreign brand, a foreign analogue or
  precedent, a parent group, or a back-end supplier with no public role).
- thing: a rule, law, policy, product, plan, programme, event or place.
- historical: an organisation or brand that no longer exists or no longer trades in this market (merged, closed,
  rebranded away), even if the sources mention it.
- unclear: you cannot tell what this is from its name, summary and facts and from what you know.
Use your own knowledge of the market as well as the summary and facts. An organisation that operates in the
scenario's country or market today is market_actor, even when the summary calls it an example or precedent. Only when
you are unsure between two categories that both keep the entity, pick either.

Entities (index | name | type | summary | facts from the sources):
{entities}

Return JSON: {{"entities": [{{"index": <int>, "category": "<category>", "reason": "<short reason>"}}]}}"""


def _entity_facts(entity: Any) -> str:
    """Up to FACTS_PER_ENTITY graph facts about the entity (e.g. 'O2 merged into Three in 2015')."""
    facts = [str(edge.get("fact") or "").strip() for edge in getattr(entity, "related_edges", None) or []]
    return " ; ".join([f[:160] for f in facts if f][:FACTS_PER_ENTITY]) or "none"


def _classify_with_stronger_model(messages: list[dict[str, str]], llm: Any = None) -> dict[str, Any]:
    """The agent check needs world knowledge, so it uses Config.AGENT_CHECK_MODEL with reasoning on.
    On any failure it retries once with the default model and no reasoning."""
    if llm is not None:  # tests
        injected: dict[str, Any] = llm.chat_json(messages=messages, temperature=0.0, max_tokens=16000, thinking=True)
        return injected
    try:
        strong = LLMClient(model=Config.AGENT_CHECK_MODEL)
        return strong.chat_json(messages=messages, temperature=0.0, max_tokens=16000, thinking=True)
    except Exception as e:
        if Config.AGENT_CHECK_MODEL == Config.LLM_MODEL_NAME:
            raise
        logger.warning(f"Agent check with {Config.AGENT_CHECK_MODEL} failed ({type(e).__name__}); using default model")
        return LLMClient().chat_json(messages=messages, temperature=0.0, max_tokens=4000)


def drop_irrelevant_agents(filtered: FilteredEntities, simulation_requirement: str, llm: Any = None) -> None:
    """Have the LLM classify each entity (AgentCategory) and drop sources, things and entities not active in
    this market. Fails open: on any error, an unknown category, or if it would drop more than half, keep."""
    entities = filtered.entities
    if len(entities) < 3 or not simulation_requirement.strip():
        return
    lines = "\n".join(
        f"{i} | {e.name} | {e.get_entity_type() or 'Entity'} | {(e.summary or '')[:300]} | {_entity_facts(e)}"
        for i, e in enumerate(entities)
    )
    messages = [
        {
            "role": "user",
            "content": AGENT_RELEVANCE_PROMPT.format(requirement=simulation_requirement[:2000], entities=lines),
        }
    ]
    try:
        result = _classify_with_stronger_model(messages, llm)

        drop: dict[int, str] = {}
        for d in result.get("entities", []):
            try:
                category = AgentCategory(str(d.get("category", "")).strip().lower())
            except ValueError:
                continue  # unknown category: keep
            if category in DROP_CATEGORIES and "index" in d:
                drop[int(d["index"])] = f"{category.value}: {d.get('reason', '')}"
    except Exception as e:
        logger.warning(f"Agent relevance check failed, keeping all {len(entities)} entities: {type(e).__name__}")
        return
    drop = {i: r for i, r in drop.items() if 0 <= i < len(entities)}
    if not drop:
        return
    if len(drop) > len(entities) // 2:
        logger.warning(f"Agent relevance check wanted to drop {len(drop)} of {len(entities)}; keeping all")
        return
    for i, reason in sorted(drop.items()):
        logger.info(f"Not an agent in this scenario: {entities[i].name} ({reason})")
    _keep_entities(filtered, [e for i, e in enumerate(entities) if i not in drop])


class SimulationStatus(str, Enum):
    """Simulation status"""

    CREATED = "created"
    PREPARING = "preparing"
    READY = "ready"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"  # Simulation manually stopped
    COMPLETED = "completed"  # Simulation completed naturally
    FAILED = "failed"


class PlatformType(str, Enum):
    """Platform type"""

    TWITTER = "twitter"
    REDDIT = "reddit"


@dataclass
class SimulationState:
    """Simulation state"""

    simulation_id: str
    project_id: str
    graph_id: str

    # Platform enable status (twitter was dropped; runs saved before that still carry True)
    enable_twitter: bool = False
    enable_reddit: bool = True

    # Status
    status: SimulationStatus = SimulationStatus.CREATED

    # Preparation phase data
    entities_count: int = 0
    profiles_count: int = 0
    entity_types: list[str] = field(default_factory=list)

    # Config generation info
    config_generated: bool = False
    config_reasoning: str = ""

    # Runtime data
    current_round: int = 0
    twitter_status: str = "not_started"
    reddit_status: str = "not_started"

    # Timestamps
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())

    # Error info
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Full state dict (internal use)"""
        return {
            "simulation_id": self.simulation_id,
            "project_id": self.project_id,
            "graph_id": self.graph_id,
            "enable_twitter": self.enable_twitter,
            "enable_reddit": self.enable_reddit,
            "status": self.status.value,
            "entities_count": self.entities_count,
            "profiles_count": self.profiles_count,
            "entity_types": self.entity_types,
            "config_generated": self.config_generated,
            "config_reasoning": self.config_reasoning,
            "current_round": self.current_round,
            "twitter_status": self.twitter_status,
            "reddit_status": self.reddit_status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "error": self.error,
        }

    def to_simple_dict(self) -> dict[str, Any]:
        """Simplified state dict (for API response)"""
        return {
            "simulation_id": self.simulation_id,
            "project_id": self.project_id,
            "graph_id": self.graph_id,
            "status": self.status.value,
            "entities_count": self.entities_count,
            "profiles_count": self.profiles_count,
            "entity_types": self.entity_types,
            "config_generated": self.config_generated,
            "error": self.error,
        }


class SimulationManager:
    """
    Simulation manager

    Core functions:
    1. Read and filter entities from Zep graph
    2. Generate OASIS Agent Profile
    3. Use LLM to intelligently generate simulation config parameters
    4. Prepare all files required by preset scripts
    """

    # Simulation data storage directory
    SIMULATION_DATA_DIR = os.path.join(os.path.dirname(__file__), "../../uploads/simulations")

    def __init__(self):
        # Ensure directory exists
        os.makedirs(self.SIMULATION_DATA_DIR, exist_ok=True)

        # In-memory simulation state cache
        self._simulations: dict[str, SimulationState] = {}

    def _get_simulation_dir(self, simulation_id: str) -> str:
        """Get simulation data directory"""
        sim_dir = os.path.join(self.SIMULATION_DATA_DIR, simulation_id)
        os.makedirs(sim_dir, exist_ok=True)
        return sim_dir

    def _save_simulation_state(self, state: SimulationState):
        """Save simulation state to file"""
        sim_dir = self._get_simulation_dir(state.simulation_id)
        state_file = os.path.join(sim_dir, "state.json")

        state.updated_at = datetime.now().isoformat()

        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(state.to_dict(), f, ensure_ascii=False, indent=2)

        self._simulations[state.simulation_id] = state

    def _load_simulation_state(self, simulation_id: str) -> SimulationState | None:
        """Load simulation state from file"""
        if simulation_id in self._simulations:
            return self._simulations[simulation_id]

        sim_dir = self._get_simulation_dir(simulation_id)
        state_file = os.path.join(sim_dir, "state.json")

        if not os.path.exists(state_file):
            return None

        with open(state_file, encoding="utf-8") as f:
            data = json.load(f)

        state = SimulationState(
            simulation_id=simulation_id,
            project_id=data.get("project_id", ""),
            graph_id=data.get("graph_id", ""),
            enable_twitter=data.get("enable_twitter", True),
            enable_reddit=data.get("enable_reddit", True),
            status=SimulationStatus(data.get("status", "created")),
            entities_count=data.get("entities_count", 0),
            profiles_count=data.get("profiles_count", 0),
            entity_types=data.get("entity_types", []),
            config_generated=data.get("config_generated", False),
            config_reasoning=data.get("config_reasoning", ""),
            current_round=data.get("current_round", 0),
            twitter_status=data.get("twitter_status", "not_started"),
            reddit_status=data.get("reddit_status", "not_started"),
            created_at=data.get("created_at", datetime.now().isoformat()),
            updated_at=data.get("updated_at", datetime.now().isoformat()),
            error=data.get("error"),
        )

        self._simulations[simulation_id] = state
        return state

    def create_simulation(
        self,
        project_id: str,
        graph_id: str,
        enable_twitter: bool = False,
        enable_reddit: bool = True,
    ) -> SimulationState:
        """
        Create new simulation

        Args:
            project_id: Project ID
            graph_id: Zep graph ID
            enable_twitter: Twitter was dropped (runs are reddit only); kept for saved states
            enable_reddit: Whether to enable Reddit simulation

        Returns:
            SimulationState
        """
        import uuid

        simulation_id = f"sim_{uuid.uuid4().hex[:12]}"

        state = SimulationState(
            simulation_id=simulation_id,
            project_id=project_id,
            graph_id=graph_id,
            enable_twitter=enable_twitter,
            enable_reddit=enable_reddit,
            status=SimulationStatus.CREATED,
        )

        self._save_simulation_state(state)
        logger.info(f"Created simulation: {simulation_id}, project={project_id}, graph={graph_id}")

        return state

    def prepare_simulation(
        self,
        simulation_id: str,
        simulation_requirement: str = "",
        document_text: str = "",
        defined_entity_types: list[str] | None = None,
        use_llm_for_profiles: bool = True,
        progress_callback: Callable[..., Any] | None = None,
        parallel_profile_count: int = 3,
        user_plan: str = "pro",
        time_scale_override: dict[str, Any] | None = None,
        profile_source_sim_id: str | None = None,
    ) -> SimulationState:
        """
        Prepare simulation environment (fully automated)

        Steps:
        1. Read and filter entities from Zep graph
        2. Generate OASIS Agent Profile for each entity (optional LLM enhancement, supports parallel)
        3. Use LLM to intelligently generate simulation config params (time, activity, posting frequency, etc.)
        4. Save config files and Profile files
        5. Copy preset scripts to simulation directory

        Args:
            simulation_id: Simulation ID
            simulation_requirement: Simulation requirement description (for LLM config generation)
            document_text: Original document content (for LLM to understand context)
            defined_entity_types: Predefined entity types (optional)
            use_llm_for_profiles: Whether to use LLM for detailed persona generation
            progress_callback: Progress callback (stage, progress, message)
            parallel_profile_count: Number of parallel profile generations, default 3
            time_scale_override: time_config of the bundle's first scenario; used instead of a new one
            profile_source_sim_id: an earlier run of the same project and graph whose agents (profiles
                and entities) this run reuses instead of reading the graph and generating new personas;
                if they cannot be used, prepare logs a warning and generates new agents

        Returns:
            SimulationState
        """
        state = self._load_simulation_state(simulation_id)
        if not state:
            raise ValueError(f"Simulation does not exist: {simulation_id}")

        try:
            state.status = SimulationStatus.PREPARING
            self._save_simulation_state(state)

            sim_dir = self._get_simulation_dir(simulation_id)

            max_agents, _ = Config.simulation_limits(user_plan)
            entities = (
                self._reuse_agents(state, sim_dir, profile_source_sim_id, max_agents) if profile_source_sim_id else None
            )
            if entities is not None:
                if progress_callback:
                    progress_callback(
                        "generating_profiles",
                        100,
                        f"Reused {len(entities)} agents from the bundle's first scenario",
                        current=len(entities),
                        total=len(entities),
                    )
            else:
                # ========== Phase 1: Read and filter entities ==========
                if progress_callback:
                    progress_callback("reading", 0, "Connecting to knowledge graph...")

                reader = ZepEntityReader()

                if progress_callback:
                    progress_callback("reading", 30, "Reading node data...")

                filtered = reader.filter_defined_entities(
                    graph_id=state.graph_id, defined_entity_types=defined_entity_types, enrich_with_edges=True
                )
                drop_non_actor_entities(filtered)
                if progress_callback:
                    progress_callback("reading", 60, "Checking which entities can act in this scenario...")
                drop_irrelevant_agents(filtered, simulation_requirement)

                cap_agents(filtered, max_agents)

                state.entities_count = filtered.filtered_count
                state.entity_types = list(filtered.entity_types)

                if progress_callback:
                    progress_callback(
                        "reading",
                        100,
                        f"Done, {filtered.filtered_count} entities total",
                        current=filtered.filtered_count,
                        total=filtered.filtered_count,
                    )

                if filtered.filtered_count == 0:
                    state.status = SimulationStatus.FAILED
                    state.error = "No entities matching criteria found, please check if graph is built correctly"
                    self._save_simulation_state(state)
                    return state

                # ========== Phase 2: Generate Agent Profile ==========
                total_entities = len(filtered.entities)

                if progress_callback:
                    progress_callback(
                        "generating_profiles", 0, "Starting generation...", current=0, total=total_entities
                    )

                # Pass graph_id to enable Zep retrieval for richer context
                generator = OasisProfileGenerator(graph_id=state.graph_id)

                def profile_progress(current, total, msg):
                    if progress_callback:
                        progress_callback(
                            "generating_profiles",
                            int(current / total * 100),
                            msg,
                            current=current,
                            total=total,
                            item_name=msg,
                        )

                # Set realtime save file path (prefer Reddit JSON format)
                realtime_output_path = None
                realtime_platform = "reddit"
                if state.enable_reddit:
                    realtime_output_path = os.path.join(sim_dir, "reddit_profiles.json")
                    realtime_platform = "reddit"
                elif state.enable_twitter:
                    realtime_output_path = os.path.join(sim_dir, "twitter_profiles.csv")
                    realtime_platform = "twitter"

                profiles = generator.generate_profiles_from_entities(
                    entities=filtered.entities,
                    use_llm=use_llm_for_profiles,
                    progress_callback=profile_progress,
                    graph_id=state.graph_id,  # Pass graph_id for Zep retrieval
                    parallel_count=parallel_profile_count,  # Parallel generation count
                    realtime_output_path=realtime_output_path,  # Realtime save path
                    output_platform=realtime_platform,  # Output format
                )

                state.profiles_count = len(profiles)

                # Save Profile files (note: Twitter uses CSV, Reddit uses JSON)
                # Reddit was already saved in realtime during generation, save again here for completeness
                if progress_callback:
                    progress_callback(
                        "generating_profiles",
                        95,
                        "Saving Profile files...",
                        current=total_entities,
                        total=total_entities,
                    )

                if state.enable_reddit:
                    generator.save_profiles(
                        profiles=profiles, file_path=os.path.join(sim_dir, "reddit_profiles.json"), platform="reddit"
                    )

                if state.enable_twitter:
                    # Twitter uses CSV format! This is an OASIS requirement
                    generator.save_profiles(
                        profiles=profiles, file_path=os.path.join(sim_dir, "twitter_profiles.csv"), platform="twitter"
                    )

                if progress_callback:
                    progress_callback(
                        "generating_profiles",
                        100,
                        f"Done, {len(profiles)} profiles total",
                        current=len(profiles),
                        total=len(profiles),
                    )

                entities = filtered.entities
                self._save_agent_entities(sim_dir, entities)

            # ========== Phase 3: LLM intelligent simulation config generation ==========
            if progress_callback:
                progress_callback("generating_config", 0, "Analyzing simulation requirements...", current=0, total=3)

            config_generator = SimulationConfigGenerator()

            if progress_callback:
                progress_callback("generating_config", 30, "Calling LLM to generate config...", current=1, total=3)

            sim_params = config_generator.generate_config(
                simulation_id=simulation_id,
                project_id=state.project_id,
                graph_id=state.graph_id,
                simulation_requirement=simulation_requirement,
                document_text=document_text,
                entities=entities,
                enable_twitter=state.enable_twitter,
                enable_reddit=state.enable_reddit,
                time_scale_override=time_scale_override,
            )

            if progress_callback:
                progress_callback("generating_config", 70, "Saving config file...", current=2, total=3)

            # Save config file
            config_path = os.path.join(sim_dir, "simulation_config.json")
            with open(config_path, "w", encoding="utf-8") as f:
                f.write(sim_params.to_json())

            state.config_generated = True
            state.config_reasoning = sim_params.generation_reasoning

            if progress_callback:
                progress_callback("generating_config", 100, "Config generation complete", current=3, total=3)

            # Note: Run scripts stay in backend/scripts/, no longer copied to simulation dir
            # When starting simulation, simulation_runner runs scripts from scripts/ directory

            # Update state
            state.status = SimulationStatus.READY
            self._save_simulation_state(state)

            logger.info(
                f"Simulation preparation complete: {simulation_id}, "
                f"entities={state.entities_count}, profiles={state.profiles_count}"
            )

            return state

        except Exception as e:
            logger.error(f"Simulation preparation failed: {simulation_id}, error={str(e)}")
            import traceback

            logger.error(traceback.format_exc())
            state.status = SimulationStatus.FAILED
            state.error = str(e)
            self._save_simulation_state(state)
            raise

    def _reuse_agents(
        self, state: SimulationState, sim_dir: str, source_id: str, max_agents: int
    ) -> list[EntityNode] | None:
        """Copy the agents of an earlier run of the same project and graph into this run (a bundle's cast).

        Writes this run's profile files and agent counts and returns the agents' entities in agent order, so
        the config (agent_configs[i], opening posts) is made for the same agents as the profiles. Returns
        None, with a warning, when the source cannot be used; prepare then generates new agents.
        """

        def unusable(reason: str) -> list[EntityNode] | None:
            logger.warning(
                f"Not reusing the agents of {source_id!r} for {state.simulation_id}: {reason}; generating new agents"
            )
            return None

        if not _is_dir_name(source_id) or source_id == state.simulation_id:
            return unusable("not a simulation id")
        source_dir = os.path.join(self.SIMULATION_DATA_DIR, source_id)  # not _get_simulation_dir: it creates it
        source_state = _read_json(os.path.join(source_dir, "state.json"))
        if not isinstance(source_state, dict) or (source_state.get("project_id"), source_state.get("graph_id")) != (
            state.project_id,
            state.graph_id,
        ):
            return unusable("not a run of the same project and graph")
        profiles = _read_json(os.path.join(source_dir, "reddit_profiles.json"))
        saved = _read_json(os.path.join(source_dir, AGENT_ENTITIES_FILE))
        if not isinstance(profiles, list) or not isinstance(saved, list) or not profiles or len(profiles) != len(saved):
            return unusable("its profiles and agent list are missing or differ")
        if len(profiles) > max_agents:
            return unusable(f"{len(profiles)} agents is more than this plan allows ({max_agents})")
        for i, (profile, entity) in enumerate(zip(profiles, saved, strict=True)):
            if not (
                isinstance(profile, dict)
                and isinstance(entity, dict)
                and profile.get("user_id") == i
                and isinstance(entity.get("name"), str)
                and profile.get("name") == entity["name"]
                and isinstance(entity.get("labels"), list)
            ):
                return unusable(f"agent {i} does not match its profile")

        entities = [
            EntityNode(
                uuid=str(e.get("uuid") or ""),
                name=e["name"],
                labels=[str(label) for label in e["labels"]],
                summary=str(e.get("summary") or ""),
                attributes={},
            )
            for e in saved
        ]
        with open(os.path.join(sim_dir, "reddit_profiles.json"), "w", encoding="utf-8") as f:
            json.dump(profiles, f, ensure_ascii=False, indent=2)
        twitter_csv = os.path.join(source_dir, "twitter_profiles.csv")
        if os.path.exists(twitter_csv):
            shutil.copyfile(twitter_csv, os.path.join(sim_dir, "twitter_profiles.csv"))
        self._save_agent_entities(sim_dir, entities)

        state.entities_count = state.profiles_count = len(entities)
        state.entity_types = sorted({t for t in (e.get_entity_type() for e in entities) if t})
        logger.info(f"Reused {len(entities)} agents of {source_id} for {state.simulation_id}")
        return entities

    @staticmethod
    def _save_agent_entities(sim_dir: str, entities: list[EntityNode]) -> None:
        # Only what the config generator reads. Without this file a later scenario generates new agents.
        data = [{"uuid": e.uuid, "name": e.name, "labels": e.labels, "summary": e.summary} for e in entities]
        try:
            with open(os.path.join(sim_dir, AGENT_ENTITIES_FILE), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except OSError as e:
            logger.warning(f"Could not save {AGENT_ENTITIES_FILE} ({type(e).__name__}); its agents cannot be reused")

    def get_simulation(self, simulation_id: str) -> SimulationState | None:
        """Get simulation state"""
        return self._load_simulation_state(simulation_id)

    def list_simulations(self, project_id: str | None = None) -> list[SimulationState]:
        """List all simulations"""
        simulations = []

        if os.path.exists(self.SIMULATION_DATA_DIR):
            for sim_id in os.listdir(self.SIMULATION_DATA_DIR):
                # Skip hidden files (e.g. .DS_Store) and non-directory files
                sim_path = os.path.join(self.SIMULATION_DATA_DIR, sim_id)
                if sim_id.startswith(".") or not os.path.isdir(sim_path):
                    continue

                state = self._load_simulation_state(sim_id)
                if state and (project_id is None or state.project_id == project_id):
                    simulations.append(state)

        return simulations

    def get_profiles(self, simulation_id: str, platform: str = "reddit") -> list[dict[str, Any]]:
        """Get simulation Agent Profile"""
        state = self._load_simulation_state(simulation_id)
        if not state:
            raise ValueError(f"Simulation does not exist: {simulation_id}")

        sim_dir = self._get_simulation_dir(simulation_id)
        profile_path = os.path.join(sim_dir, f"{platform}_profiles.json")

        if not os.path.exists(profile_path):
            return []

        with open(profile_path, encoding="utf-8") as f:
            return json.load(f)

    def get_simulation_config(self, simulation_id: str) -> dict[str, Any] | None:
        """Get simulation config"""
        sim_dir = self._get_simulation_dir(simulation_id)
        config_path = os.path.join(sim_dir, "simulation_config.json")

        if not os.path.exists(config_path):
            return None

        with open(config_path, encoding="utf-8") as f:
            return json.load(f)

    def get_run_instructions(self, simulation_id: str) -> dict[str, str]:
        """Get run instructions"""
        sim_dir = self._get_simulation_dir(simulation_id)
        config_path = os.path.join(sim_dir, "simulation_config.json")
        scripts_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../scripts"))

        return {
            "simulation_dir": sim_dir,
            "scripts_dir": scripts_dir,
            "config_file": config_path,
            "commands": {
                "reddit": f"python {scripts_dir}/run_parallel_simulation.py --config {config_path}",
            },
            "instructions": (
                f"1. Activate conda env: conda activate glas\n"
                f"2. Run simulation (scripts in {scripts_dir}):\n"
                f"   python {scripts_dir}/run_parallel_simulation.py --config {config_path}"
            ),
        }
