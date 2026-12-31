"""
Intelligent Simulation Configuration Generator
Uses LLM to automatically generate detailed simulation parameters based on simulation requirements,
document content, and graph information. Fully automated, no manual parameter setting required.

Uses a step-by-step generation strategy to avoid failures from generating overly long content at once:
1. Generate time configuration
2. Generate event configuration
3. Generate Agent configurations in batches
4. Generate platform configuration
"""

import json
import math
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from openai import OpenAI

from ..config import Config
from ..utils.llm_client import no_thinking_kwargs
from ..utils.logger import get_logger
from .zep_entity_reader import EntityNode

logger = get_logger("glas.simulation_config")

# China timezone activity schedule (Beijing time)
CHINA_TIMEZONE_CONFIG = {
    # Late night hours (almost no activity)
    "dead_hours": [0, 1, 2, 3, 4, 5],
    # Morning hours (gradually waking up)
    "morning_hours": [6, 7, 8],
    # Working hours
    "work_hours": [9, 10, 11, 12, 13, 14, 15, 16, 17, 18],
    # Evening peak (most active)
    "peak_hours": [19, 20, 21, 22],
    # Night hours (declining activity)
    "night_hours": [23],
    # Activity coefficients
    "activity_multipliers": {
        "dead": 0.05,  # Early morning, almost nobody
        "morning": 0.4,  # Morning, gradually active
        "work": 0.7,  # Working hours, moderate
        "peak": 1.5,  # Evening peak
        "night": 0.5,  # Late night decline
    },
}


def _describe_hours(hours: float) -> str:
    """Readable span for reasoning text: 4320 -> '6 months', 432 -> '18 days', 10 -> '10 hours'."""
    for unit, size, min_hours in (("month", 720, 1440), ("day", 24, 48), ("hour", 1, 0)):
        if hours >= min_hours:
            value = round(hours / size, 1)
            return f"{value:g} {unit}{'' if value == 1 else 's'}"
    return f"{hours:g} hours"


@dataclass
class AgentActivityConfig:
    """Activity configuration for a single Agent"""

    agent_id: int
    entity_uuid: str
    entity_name: str
    entity_type: str

    # Activity level (0.0-1.0)
    activity_level: float = 0.5  # Overall activity level

    # Posting frequency (expected posts per hour)
    posts_per_hour: float = 1.0
    comments_per_hour: float = 2.0

    # Active hours (24-hour format, 0-23)
    active_hours: list[int] = field(default_factory=lambda: list(range(8, 23)))

    # Response speed (reaction delay to trending events, in simulated minutes)
    response_delay_min: int = 5
    response_delay_max: int = 60

    # Sentiment bias (-1.0 to 1.0, negative to positive)
    sentiment_bias: float = 0.0

    # Stance (attitude toward specific topics)
    stance: str = "neutral"  # supportive, opposing, neutral, observer

    # Influence weight (determines probability of posts being seen by other Agents)
    influence_weight: float = 1.0


@dataclass
class TimeSimulationConfig:
    """Time simulation configuration (based on China timezone activity patterns)"""

    # Total simulation duration (in simulated hours); OASIS runs total * 60 / minutes_per_round rounds
    total_simulation_hours: int = 72  # Default: simulate 72 hours (3 days)

    # Time per round (simulated minutes) - default 60 minutes (1 hour), accelerated time flow
    minutes_per_round: int = 60

    # The horizon the scenario asks about (e.g. six months = 4320), before the round budget
    # clamps total_simulation_hours. hours_represented_per_round = horizon / rounds run, so a
    # long horizon compressed into few rounds says how much scenario time each round stands for.
    scenario_horizon_hours: int = 72
    hours_represented_per_round: float = 1.0

    # Range of Agents activated per hour
    agents_per_hour_min: int = 5
    agents_per_hour_max: int = 20

    # Peak hours (19-22, most active time in China)
    peak_hours: list[int] = field(default_factory=lambda: [19, 20, 21, 22])
    peak_activity_multiplier: float = 1.5

    # Off-peak hours (midnight 0-5am, almost no activity)
    off_peak_hours: list[int] = field(default_factory=lambda: [0, 1, 2, 3, 4, 5])
    off_peak_activity_multiplier: float = 0.05  # Extremely low activity in early morning

    # Morning hours
    morning_hours: list[int] = field(default_factory=lambda: [6, 7, 8])
    morning_activity_multiplier: float = 0.4

    # Working hours
    work_hours: list[int] = field(default_factory=lambda: [9, 10, 11, 12, 13, 14, 15, 16, 17, 18])
    work_activity_multiplier: float = 0.7


@dataclass
class EventConfig:
    """Event configuration"""

    # Initial events (trigger events at simulation start)
    initial_posts: list[dict[str, Any]] = field(default_factory=list)

    # Scheduled events (triggered at specific times)
    scheduled_events: list[dict[str, Any]] = field(default_factory=list)

    # Hot topic keywords
    hot_topics: list[str] = field(default_factory=list)

    # Narrative direction for public discourse
    narrative_direction: str = ""


@dataclass
class PlatformConfig:
    """Platform-specific configuration"""

    platform: str  # twitter or reddit

    # Recommendation algorithm weights
    recency_weight: float = 0.4  # Recency
    popularity_weight: float = 0.3  # Popularity
    relevance_weight: float = 0.3  # Relevance

    # Viral threshold (number of interactions to trigger viral spread)
    viral_threshold: int = 10

    # Echo chamber strength (degree of similar viewpoint clustering)
    echo_chamber_strength: float = 0.5


@dataclass
class SimulationParameters:
    """Complete simulation parameter configuration"""

    # Basic information
    simulation_id: str
    project_id: str
    graph_id: str
    simulation_requirement: str

    # Time configuration
    time_config: TimeSimulationConfig = field(default_factory=TimeSimulationConfig)

    # Agent configuration list
    agent_configs: list[AgentActivityConfig] = field(default_factory=list)

    # Event configuration
    event_config: EventConfig = field(default_factory=EventConfig)

    # Platform configuration
    twitter_config: PlatformConfig | None = None
    reddit_config: PlatformConfig | None = None

    # LLM configuration
    llm_model: str = ""
    llm_base_url: str = ""

    # Generation metadata
    generated_at: str = field(default_factory=lambda: datetime.now().isoformat())
    generation_reasoning: str = ""  # LLM reasoning explanation

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary"""
        time_dict = asdict(self.time_config)
        return {
            "simulation_id": self.simulation_id,
            "project_id": self.project_id,
            "graph_id": self.graph_id,
            "simulation_requirement": self.simulation_requirement,
            "time_config": time_dict,
            "agent_configs": [asdict(a) for a in self.agent_configs],
            "event_config": asdict(self.event_config),
            "twitter_config": asdict(self.twitter_config) if self.twitter_config else None,
            "reddit_config": asdict(self.reddit_config) if self.reddit_config else None,
            "llm_model": self.llm_model,
            "llm_base_url": self.llm_base_url,
            "generated_at": self.generated_at,
            "generation_reasoning": self.generation_reasoning,
        }

    def to_json(self, indent: int = 2) -> str:
        """Convert to JSON string"""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


class SimulationConfigGenerator:
    """
    Intelligent Simulation Configuration Generator

    Uses LLM to analyse simulation requirements, document content, and graph entity information
    to automatically generate optimal simulation parameter configuration

    Step-by-step generation strategy:
    1. Generate time and event configurations (lightweight)
    2. Generate Agent configurations in batches (10-20 per batch)
    3. Generate platform configuration
    """

    # Maximum context character count
    MAX_CONTEXT_LENGTH = 50000
    # Number of Agents per batch
    AGENTS_PER_BATCH = 15

    # Context truncation length per step (character count)
    TIME_CONFIG_CONTEXT_LENGTH = 10000  # Time configuration
    EVENT_CONFIG_CONTEXT_LENGTH = 8000  # Event configuration
    ENTITY_SUMMARY_LENGTH = 300  # Entity summary
    AGENT_SUMMARY_LENGTH = 300  # Entity summary in Agent configuration
    ENTITIES_PER_TYPE_DISPLAY = 20  # Number of entities displayed per type

    def __init__(self, api_key: str | None = None, base_url: str | None = None, model_name: str | None = None):
        self.api_key = api_key or Config.LLM_API_KEY
        self.base_url = base_url or Config.LLM_BASE_URL
        self.model_name = model_name or Config.LLM_MODEL_NAME

        if not self.api_key:
            raise ValueError("LLM_API_KEY is not configured")

        self.client = OpenAI(api_key=self.api_key, base_url=self.base_url)

    def generate_config(
        self,
        simulation_id: str,
        project_id: str,
        graph_id: str,
        simulation_requirement: str,
        document_text: str,
        entities: list[EntityNode],
        enable_twitter: bool = True,
        enable_reddit: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
        time_scale_override: dict[str, Any] | None = None,
    ) -> SimulationParameters:
        """
        Intelligently generate complete simulation configuration (step-by-step)

        Args:
            simulation_id: Simulation ID
            project_id: Project ID
            graph_id: Graph ID
            simulation_requirement: Simulation requirement description
            document_text: Original document content
            entities: Filtered entity list
            enable_twitter: Whether to enable Twitter
            enable_reddit: Whether to enable Reddit
            progress_callback: Progress callback function(current_step, total_steps, message)
            time_scale_override: A saved time_config (another run's simulation_config.json) to use
                instead of asking the LLM, so every scenario of a bundle runs on the same time scale

        Returns:
            SimulationParameters: Complete simulation parameters
        """
        logger.info(
            f"Starting intelligent simulation config generation: simulation_id={simulation_id}, entity_count={len(entities)}"
        )

        # Calculate total steps
        num_batches = math.ceil(len(entities) / self.AGENTS_PER_BATCH)
        total_steps = 3 + num_batches  # Time config + event config + N Agent batches + platform config
        current_step = 0

        def report_progress(step: int, message: str):
            nonlocal current_step
            current_step = step
            if progress_callback:
                progress_callback(step, total_steps, message)
            logger.info(f"[{step}/{total_steps}] {message}")

        # 1. Build base context information
        context = self._build_context(
            simulation_requirement=simulation_requirement, document_text=document_text, entities=entities
        )

        reasoning_parts = []

        # ========== Step 1: Generate time configuration ==========
        num_entities = len(entities)
        if time_scale_override:
            report_progress(1, "Using the bundle's time configuration...")
            # The saved total_simulation_hours is already clamped to the round budget; start again
            # from the scenario horizon so the same clamp gives the same rounds and per-round time.
            # _parse_time_config re-checks agents_per_hour against this run's agent count.
            time_config_result = {
                **time_scale_override,
                "total_simulation_hours": time_scale_override.get("scenario_horizon_hours")
                or time_scale_override.get("total_simulation_hours", 72),
                "reasoning": "same time scale as the bundle's first scenario",
            }
        else:
            report_progress(1, "Generating time configuration...")
            time_config_result = self._generate_time_config(context, num_entities)
        time_config = self._parse_time_config(time_config_result, num_entities)
        horizon_note, compressed = self._fit_horizon_to_rounds(time_config, Config.OASIS_DEFAULT_MAX_ROUNDS)
        reasoning_parts.append(horizon_note)
        if not compressed:
            # When compressed, the LLM's own rationale describes the full horizon
            # ("spans six months") as if the run covered it hour by hour; leave it out.
            reasoning_parts.append(f"Time config: {time_config_result.get('reasoning', 'Success')}")

        # ========== Step 2: Generate event configuration ==========
        report_progress(2, "Generating event configuration and hot topics...")
        event_config_result = self._generate_event_config(context, simulation_requirement, entities)
        event_config = self._parse_event_config(event_config_result)
        reasoning_parts.append(f"Event config: {event_config_result.get('reasoning', 'Success')}")

        # ========== Steps 3-N: Generate Agent configurations in batches ==========
        all_agent_configs = []
        for batch_idx in range(num_batches):
            start_idx = batch_idx * self.AGENTS_PER_BATCH
            end_idx = min(start_idx + self.AGENTS_PER_BATCH, len(entities))
            batch_entities = entities[start_idx:end_idx]

            report_progress(3 + batch_idx, f"Generating Agent configs ({start_idx + 1}-{end_idx}/{len(entities)})...")

            batch_configs = self._generate_agent_configs_batch(
                context=context,
                entities=batch_entities,
                start_idx=start_idx,
                simulation_requirement=simulation_requirement,
            )
            all_agent_configs.extend(batch_configs)

        reasoning_parts.append(f"Agent config: Successfully generated {len(all_agent_configs)}")

        # ========== Assign publisher Agents to initial posts ==========
        logger.info("Assigning suitable publisher Agents to initial posts...")
        event_config = self._assign_initial_post_agents(event_config, all_agent_configs)
        assigned_count = len([p for p in event_config.initial_posts if p.get("poster_agent_id") is not None])
        reasoning_parts.append(f"Initial post assignment: {assigned_count} posts assigned to publishers")

        # ========== Final step: Generate platform configuration ==========
        report_progress(total_steps, "Generating platform configuration...")
        twitter_config = None
        reddit_config = None

        if enable_twitter:
            twitter_config = PlatformConfig(
                platform="twitter",
                recency_weight=0.4,
                popularity_weight=0.3,
                relevance_weight=0.3,
                viral_threshold=10,
                echo_chamber_strength=0.5,
            )

        if enable_reddit:
            reddit_config = PlatformConfig(
                platform="reddit",
                recency_weight=0.3,
                popularity_weight=0.4,
                relevance_weight=0.3,
                viral_threshold=15,
                echo_chamber_strength=0.6,
            )

        # Build final parameters
        params = SimulationParameters(
            simulation_id=simulation_id,
            project_id=project_id,
            graph_id=graph_id,
            simulation_requirement=simulation_requirement,
            time_config=time_config,
            agent_configs=all_agent_configs,
            event_config=event_config,
            twitter_config=twitter_config,
            reddit_config=reddit_config,
            llm_model=self.model_name,
            llm_base_url=self.base_url,
            generation_reasoning=" | ".join(reasoning_parts),
        )

        logger.info(f"Simulation config generation complete: {len(params.agent_configs)} Agent configs")

        return params

    def _build_context(self, simulation_requirement: str, document_text: str, entities: list[EntityNode]) -> str:
        """Build LLM context, truncated to maximum length"""

        # Entity summary
        entity_summary = self._summarize_entities(entities)

        # Build context
        context_parts = [
            f"## Simulation Requirement\n{simulation_requirement}",
            f"\n## Entity Information ({len(entities)} entities)\n{entity_summary}",
        ]

        current_length = sum(len(p) for p in context_parts)
        remaining_length = self.MAX_CONTEXT_LENGTH - current_length - 500  # Leave 500 char buffer

        if remaining_length > 0 and document_text:
            doc_text = document_text[:remaining_length]
            if len(document_text) > remaining_length:
                doc_text += "\n...(document truncated)"
            context_parts.append(f"\n## Original Document Content\n{doc_text}")

        return "\n".join(context_parts)

    def _summarize_entities(self, entities: list[EntityNode]) -> str:
        """Generate entity summary"""
        lines = []

        # Group by type
        by_type: dict[str, list[EntityNode]] = {}
        for e in entities:
            t = e.get_entity_type() or "Unknown"
            if t not in by_type:
                by_type[t] = []
            by_type[t].append(e)

        for entity_type, type_entities in by_type.items():
            lines.append(f"\n### {entity_type} ({len(type_entities)} entities)")
            # Use configured display count and summary length
            display_count = self.ENTITIES_PER_TYPE_DISPLAY
            summary_len = self.ENTITY_SUMMARY_LENGTH
            for e in type_entities[:display_count]:
                summary_preview = (e.summary[:summary_len] + "...") if len(e.summary) > summary_len else e.summary
                lines.append(f"- {e.name}: {summary_preview}")
            if len(type_entities) > display_count:
                lines.append(f"  ... and {len(type_entities) - display_count} more")

        return "\n".join(lines)

    def _call_llm_with_retry(self, prompt: str, system_prompt: str) -> dict[str, Any]:
        """LLM call with retry and JSON repair logic"""

        max_attempts = 3
        last_error: Exception | None = None

        for attempt in range(max_attempts):
            try:
                response = self.client.chat.completions.create(
                    model=self.model_name,
                    messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}],
                    response_format={"type": "json_object"},
                    temperature=0.7 - (attempt * 0.1),  # Lower temperature on each retry
                    # No max_tokens set, letting the LLM generate freely
                    **no_thinking_kwargs(self.base_url),
                )

                content = response.choices[0].message.content or ""
                finish_reason = response.choices[0].finish_reason

                # Check if output was truncated
                if finish_reason == "length":
                    logger.warning(f"LLM output truncated (attempt {attempt + 1})")
                    content = self._fix_truncated_json(content)

                # Try to parse JSON
                try:
                    return json.loads(content)
                except json.JSONDecodeError as e:
                    logger.warning(f"JSON parse failed (attempt {attempt + 1}): {str(e)[:80]}")

                    # Try to fix JSON
                    fixed = self._try_fix_config_json(content)
                    if fixed:
                        return fixed

                    last_error = e

            except Exception as e:
                logger.warning(f"LLM call failed (attempt {attempt + 1}): {str(e)[:80]}")
                last_error = e
                import time

                time.sleep(2 * (attempt + 1))

        raise last_error or Exception("LLM call failed")

    def _fix_truncated_json(self, content: str) -> str:
        """Fix truncated JSON"""
        content = content.strip()

        # Count unclosed brackets
        open_braces = content.count("{") - content.count("}")
        open_brackets = content.count("[") - content.count("]")

        # Check for unclosed strings
        if content and content[-1] not in '",}]':
            content += '"'

        # Close brackets
        content += "]" * open_brackets
        content += "}" * open_braces

        return content

    def _try_fix_config_json(self, content: str) -> dict[str, Any] | None:
        """Attempt to fix configuration JSON"""
        import re

        # Fix truncation
        content = self._fix_truncated_json(content)

        # Extract JSON portion
        json_match = re.search(r"\{[\s\S]*\}", content)
        if json_match:
            json_str = json_match.group()

            # Remove newlines from strings
            def fix_string(match):
                s = match.group(0)
                s = s.replace("\n", " ").replace("\r", " ")
                s = re.sub(r"\s+", " ", s)
                return s

            json_str = re.sub(r'"[^"\\]*(?:\\.[^"\\]*)*"', fix_string, json_str)

            try:
                return json.loads(json_str)
            except (json.JSONDecodeError, ValueError, TypeError):
                # Try removing all control characters
                json_str = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", json_str)
                json_str = re.sub(r"\s+", " ", json_str)
                try:
                    return json.loads(json_str)
                except (json.JSONDecodeError, ValueError, TypeError):
                    pass

        return None

    @staticmethod
    def _fit_horizon_to_rounds(time_config: TimeSimulationConfig, max_rounds: int) -> tuple[str, bool]:
        """Keep the scenario's horizon as data and fit the run into at most ``max_rounds`` rounds.

        The LLM's total_simulation_hours is the horizon the scenario asks about. A horizon
        longer than the round budget allows is clamped (OASIS_DEFAULT_MAX_ROUNDS), so each
        round then stands for horizon / rounds of scenario time. Mutates time_config in place
        and returns (reasoning line, whether the horizon was compressed).
        """
        horizon = max(int(time_config.total_simulation_hours or 72), 1)
        minutes_per_round = max(int(time_config.minutes_per_round or 60), 30)
        time_config.minutes_per_round = minutes_per_round
        hours_for_max = max_rounds * minutes_per_round / 60
        compressed = horizon > hours_for_max
        if compressed:
            time_config.total_simulation_hours = int(hours_for_max)
        rounds = max(1, int(time_config.total_simulation_hours * 60 / minutes_per_round))
        per_round = horizon / rounds

        time_config.scenario_horizon_hours = horizon
        time_config.hours_represented_per_round = round(per_round, 2)

        if compressed:
            note = (
                f"Scenario horizon: {_describe_hours(horizon)}; run as {rounds} rounds, each standing for "
                f"about {_describe_hours(per_round)} (compressed time, OASIS_DEFAULT_MAX_ROUNDS={max_rounds})"
            )
        else:
            note = (
                f"Scenario horizon: {_describe_hours(horizon)}; run as {rounds} rounds of {minutes_per_round} minutes"
            )
        return note, compressed

    def _generate_time_config(self, context: str, num_entities: int) -> dict[str, Any]:
        """Generate time configuration"""
        # Use configured context truncation length
        context_truncated = context[: self.TIME_CONFIG_CONTEXT_LENGTH]

        # Calculate maximum allowed value (90% of agent count)
        max_agents_allowed = max(1, int(num_entities * 0.9))

        prompt = f"""Based on the following simulation requirements, generate a time simulation configuration.

{context_truncated}

## Task
Generate a time configuration JSON.

### Guidelines (adjust based on the specific event and participant demographics):
- Determine the timezone and activity patterns based on the stakeholder demographics in the simulation
- Midnight 0-5am: very low activity (activity coefficient 0.05)
- Morning 6-8am: gradually increasing activity (activity coefficient 0.4)
- Working hours 9am-6pm: moderate activity (activity coefficient 0.7)
- Evening 7-10pm: peak period (activity coefficient 1.5)
- After 11pm: declining activity (activity coefficient 0.5)
- **Important**: Adjust time periods based on the event nature and participant characteristics
  - e.g.: healthcare professionals may peak during lunch breaks; media active all day; official bodies only during work hours
  - e.g.: breaking news may generate late-night discussion

### Return JSON format (no markdown)

Example:
{{
    "total_simulation_hours": 72,
    "minutes_per_round": 60,
    "agents_per_hour_min": 5,
    "agents_per_hour_max": 50,
    "peak_hours": [19, 20, 21, 22],
    "off_peak_hours": [0, 1, 2, 3, 4, 5],
    "morning_hours": [6, 7, 8],
    "work_hours": [9, 10, 11, 12, 13, 14, 15, 16, 17, 18],
    "reasoning": "Brief explanation of the time configuration"
}}

Field descriptions:
- total_simulation_hours (int): The time horizon the scenario asks about, in hours (e.g. 72 for three days, 720 for one month, 4320 for six months). Use the horizon stated in the simulation requirement; if none is stated, use 24-168 hours. A long horizon is compressed into a fixed number of rounds, each round standing for a longer stretch of time
- minutes_per_round (int): Duration per round, 30-120 minutes, recommend 60
- agents_per_hour_min (int): Minimum agents activated per hour (range: 1-{max_agents_allowed})
- agents_per_hour_max (int): Maximum agents activated per hour (range: 1-{max_agents_allowed})
- peak_hours (int array): Peak hours, adjust based on participant demographics
- off_peak_hours (int array): Off-peak hours, typically late night/early morning
- morning_hours (int array): Morning hours
- work_hours (int array): Working hours
- reasoning (string): Brief explanation of configuration rationale"""

        system_prompt = "You are a social media simulation expert. Return pure JSON format. Configure time patterns appropriate for the stakeholder demographics described in the simulation requirement. All output must be in English."

        try:
            return self._call_llm_with_retry(prompt, system_prompt)
        except Exception as e:
            logger.warning(f"Time config LLM generation failed: {e}, using defaults")
            return self._get_default_time_config(num_entities)

    def _get_default_time_config(self, num_entities: int) -> dict[str, Any]:
        """Get default time configuration"""
        return {
            "total_simulation_hours": 72,
            "minutes_per_round": 60,  # 1 hour per round, accelerated time flow
            "agents_per_hour_min": max(1, num_entities // 15),
            "agents_per_hour_max": max(5, num_entities // 5),
            "peak_hours": [19, 20, 21, 22],
            "off_peak_hours": [0, 1, 2, 3, 4, 5],
            "morning_hours": [6, 7, 8],
            "work_hours": [9, 10, 11, 12, 13, 14, 15, 16, 17, 18],
            "reasoning": "Using default activity schedule (1 hour per round)",
        }

    def _parse_time_config(self, result: dict[str, Any], num_entities: int) -> TimeSimulationConfig:
        """Parse time configuration result and validate agents_per_hour does not exceed total agent count"""
        # Get raw values
        agents_per_hour_min = result.get("agents_per_hour_min", max(1, num_entities // 15))
        agents_per_hour_max = result.get("agents_per_hour_max", max(5, num_entities // 5))

        # Validate and correct: ensure values do not exceed total agent count
        if agents_per_hour_min > num_entities:
            logger.warning(
                f"agents_per_hour_min ({agents_per_hour_min}) exceeds total Agent count ({num_entities}), corrected"
            )
            agents_per_hour_min = max(1, num_entities // 10)

        if agents_per_hour_max > num_entities:
            logger.warning(
                f"agents_per_hour_max ({agents_per_hour_max}) exceeds total Agent count ({num_entities}), corrected"
            )
            agents_per_hour_max = max(agents_per_hour_min + 1, num_entities // 2)

        # Ensure min < max
        if agents_per_hour_min >= agents_per_hour_max:
            agents_per_hour_min = max(1, agents_per_hour_max // 2)
            logger.warning(f"agents_per_hour_min >= max, corrected to {agents_per_hour_min}")

        return TimeSimulationConfig(
            total_simulation_hours=result.get("total_simulation_hours", 72),
            minutes_per_round=result.get("minutes_per_round", 60),  # Default 1 hour per round
            agents_per_hour_min=agents_per_hour_min,
            agents_per_hour_max=agents_per_hour_max,
            peak_hours=result.get("peak_hours", [19, 20, 21, 22]),
            off_peak_hours=result.get("off_peak_hours", [0, 1, 2, 3, 4, 5]),
            off_peak_activity_multiplier=0.05,  # Almost nobody in early morning
            morning_hours=result.get("morning_hours", [6, 7, 8]),
            morning_activity_multiplier=0.4,
            work_hours=result.get("work_hours", list(range(9, 19))),
            work_activity_multiplier=0.7,
            peak_activity_multiplier=1.5,
        )

    def _generate_event_config(
        self, context: str, simulation_requirement: str, entities: list[EntityNode]
    ) -> dict[str, Any]:
        """Generate event configuration"""

        # Get available entity types for LLM reference
        list(set(e.get_entity_type() or "Unknown" for e in entities))

        # List representative entity names for each type
        type_examples: dict[str, list[Any]] = {}
        for e in entities:
            etype = e.get_entity_type() or "Unknown"
            if etype not in type_examples:
                type_examples[etype] = []
            if len(type_examples[etype]) < 3:
                type_examples[etype].append(e.name)

        type_info = "\n".join([f"- {t}: {', '.join(examples)}" for t, examples in type_examples.items()])

        # Use configured context truncation length
        context_truncated = context[: self.EVENT_CONFIG_CONTEXT_LENGTH]

        prompt = f"""Based on the following simulation requirements, generate an event configuration.

Simulation requirement: {simulation_requirement}

{context_truncated}

## Available Entity Types and Examples
{type_info}

## Task
Generate an event configuration JSON:
- Extract hot topic keywords
- Describe the direction of public discourse
- Design initial post content. **Each post must specify a poster_type (publisher type)**

**Important**: poster_type MUST be selected from the "Available Entity Types" above, so initial posts can be assigned to appropriate agents.
For example: official statements should be published by Official/GovernmentBody types, news by MediaOutlet, professional opinions by relevant professional types.

All content MUST be in English.

Return JSON format (no markdown):
{{
    "hot_topics": ["keyword1", "keyword2", ...],
    "narrative_direction": "<description of discourse direction>",
    "initial_posts": [
        {{"content": "Post content in English", "poster_type": "Entity type (must be from available types)"}},
        ...
    ],
    "reasoning": "<brief explanation>"
}}"""

        system_prompt = "You are a public discourse analysis expert. Return pure JSON format. poster_type must exactly match available entity types. All content must be in English."

        try:
            return self._call_llm_with_retry(prompt, system_prompt)
        except Exception as e:
            logger.warning(f"Event config LLM generation failed: {e}, using defaults")
            return {
                "hot_topics": [],
                "narrative_direction": "",
                "initial_posts": [],
                "reasoning": "Using default configuration",
            }

    def _parse_event_config(self, result: dict[str, Any]) -> EventConfig:
        """Parse event configuration result"""
        return EventConfig(
            initial_posts=result.get("initial_posts", []),
            scheduled_events=[],
            hot_topics=result.get("hot_topics", []),
            narrative_direction=result.get("narrative_direction", ""),
        )

    def _assign_initial_post_agents(
        self, event_config: EventConfig, agent_configs: list[AgentActivityConfig]
    ) -> EventConfig:
        """
        Assign suitable publisher Agents to initial posts

        Match the most appropriate agent_id based on each post's poster_type
        """
        if not event_config.initial_posts:
            return event_config

        # Build agent index by entity type
        agents_by_type: dict[str, list[AgentActivityConfig]] = {}
        for agent in agent_configs:
            etype = agent.entity_type.lower()
            if etype not in agents_by_type:
                agents_by_type[etype] = []
            agents_by_type[etype].append(agent)

        # Type alias mapping (handles different formats LLM may output)
        type_aliases = {
            "official": ["official", "university", "governmentagency", "government"],
            "university": ["university", "official"],
            "mediaoutlet": ["mediaoutlet", "media"],
            "student": ["student", "person"],
            "professor": ["professor", "expert", "teacher"],
            "alumni": ["alumni", "person"],
            "organization": ["organization", "ngo", "company", "group"],
            "person": ["person", "student", "alumni"],
        }

        # Track used agent indices per type to avoid reusing the same agent
        used_indices: dict[str, int] = {}

        updated_posts = []
        for post in event_config.initial_posts:
            poster_type = post.get("poster_type", "").lower()
            content = post.get("content", "")

            # Try to find a matching agent
            matched_agent_id = None

            # 1. Direct match
            if poster_type in agents_by_type:
                agents = agents_by_type[poster_type]
                idx = used_indices.get(poster_type, 0) % len(agents)
                matched_agent_id = agents[idx].agent_id
                used_indices[poster_type] = idx + 1
            else:
                # 2. Match using aliases
                for alias_key, aliases in type_aliases.items():
                    if poster_type in aliases or alias_key == poster_type:
                        for alias in aliases:
                            if alias in agents_by_type:
                                agents = agents_by_type[alias]
                                idx = used_indices.get(alias, 0) % len(agents)
                                matched_agent_id = agents[idx].agent_id
                                used_indices[alias] = idx + 1
                                break
                    if matched_agent_id is not None:
                        break

            # 3. If still not found, use the agent with highest influence
            if matched_agent_id is None:
                logger.warning(f"No matching Agent found for type '{poster_type}', using highest influence Agent")
                if agent_configs:
                    # Sort by influence and select highest
                    sorted_agents = sorted(agent_configs, key=lambda a: a.influence_weight, reverse=True)
                    matched_agent_id = sorted_agents[0].agent_id
                else:
                    matched_agent_id = 0

            updated_posts.append(
                {
                    "content": content,
                    "poster_type": post.get("poster_type", "Unknown"),
                    "poster_agent_id": matched_agent_id,
                }
            )

            logger.info(f"Initial post assignment: poster_type='{poster_type}' -> agent_id={matched_agent_id}")

        event_config.initial_posts = updated_posts
        return event_config

    def _generate_agent_configs_batch(
        self, context: str, entities: list[EntityNode], start_idx: int, simulation_requirement: str
    ) -> list[AgentActivityConfig]:
        """Generate Agent configurations in batches"""

        # Build entity information (using configured summary length)
        entity_list = []
        summary_len = self.AGENT_SUMMARY_LENGTH
        for i, e in enumerate(entities):
            entity_list.append(
                {
                    "agent_id": start_idx + i,
                    "entity_name": e.name,
                    "entity_type": e.get_entity_type() or "Unknown",
                    "summary": e.summary[:summary_len] if e.summary else "",
                }
            )

        prompt = f"""Based on the following information, generate social media activity configurations for each entity.

Simulation requirement: {simulation_requirement}

## Entity List
```json
{json.dumps(entity_list, ensure_ascii=False, indent=2)}
```

## Task
Generate activity configurations for each entity. Guidelines:
- **Time patterns should reflect the stakeholder demographics** in the simulation
- **Official bodies** (GovernmentBody/RegulatoryAgency): low activity (0.1-0.3), work hours (9-17), slow response (60-240 min), high influence (2.5-3.0)
- **Media** (MediaOutlet): medium activity (0.4-0.6), all-day activity (8-23), fast response (5-30 min), high influence (2.0-2.5)
- **Individuals** (Professional/Patient/Person): high activity (0.6-0.9), mainly evening activity (18-23), fast response (1-15 min), low influence (0.8-1.2)
- **Industry bodies/experts**: medium activity (0.4-0.6), medium-high influence (1.5-2.0)

Return JSON format (no markdown):
{{
    "agent_configs": [
        {{
            "agent_id": <must match input>,
            "activity_level": <0.0-1.0>,
            "posts_per_hour": <posting frequency>,
            "comments_per_hour": <commenting frequency>,
            "active_hours": [<list of active hours>],
            "response_delay_min": <min response delay in minutes>,
            "response_delay_max": <max response delay in minutes>,
            "sentiment_bias": <-1.0 to 1.0>,
            "stance": "<supportive/opposing/neutral/observer>",
            "influence_weight": <influence weight>
        }},
        ...
    ]
}}"""

        system_prompt = "You are a social media behaviour analysis expert. Return pure JSON. Configure activity patterns appropriate for the stakeholder demographics. All output must be in English."

        try:
            result = self._call_llm_with_retry(prompt, system_prompt)
            llm_configs = {cfg["agent_id"]: cfg for cfg in result.get("agent_configs", [])}
        except Exception as e:
            logger.warning(f"Agent config batch LLM generation failed: {e}, falling back to rule-based")
            llm_configs = {}

        # Build AgentActivityConfig objects
        configs = []
        for i, entity in enumerate(entities):
            agent_id = start_idx + i
            cfg = llm_configs.get(agent_id, {})

            # If LLM did not generate, use rule-based generation
            if not cfg:
                cfg = self._generate_agent_config_by_rule(entity)

            config = AgentActivityConfig(
                agent_id=agent_id,
                entity_uuid=entity.uuid,
                entity_name=entity.name,
                entity_type=entity.get_entity_type() or "Unknown",
                activity_level=cfg.get("activity_level", 0.5),
                posts_per_hour=cfg.get("posts_per_hour", 0.5),
                comments_per_hour=cfg.get("comments_per_hour", 1.0),
                active_hours=cfg.get("active_hours", list(range(9, 23))),
                response_delay_min=cfg.get("response_delay_min", 5),
                response_delay_max=cfg.get("response_delay_max", 60),
                sentiment_bias=cfg.get("sentiment_bias", 0.0),
                stance=cfg.get("stance", "neutral"),
                influence_weight=cfg.get("influence_weight", 1.0),
            )
            configs.append(config)

        return configs

    def _generate_agent_config_by_rule(self, entity: EntityNode) -> dict[str, Any]:
        """Generate a single Agent configuration using rules (China timezone activity patterns)"""
        entity_type = (entity.get_entity_type() or "Unknown").lower()

        if entity_type in ["university", "governmentagency", "ngo"]:
            # Official institutions: active during work hours, low frequency, high influence
            return {
                "activity_level": 0.2,
                "posts_per_hour": 0.1,
                "comments_per_hour": 0.05,
                "active_hours": list(range(9, 18)),  # 9:00-17:59
                "response_delay_min": 60,
                "response_delay_max": 240,
                "sentiment_bias": 0.0,
                "stance": "neutral",
                "influence_weight": 3.0,
            }
        elif entity_type in ["mediaoutlet"]:
            # Media: active all day, moderate frequency, high influence
            return {
                "activity_level": 0.5,
                "posts_per_hour": 0.8,
                "comments_per_hour": 0.3,
                "active_hours": list(range(7, 24)),  # 7:00-23:59
                "response_delay_min": 5,
                "response_delay_max": 30,
                "sentiment_bias": 0.0,
                "stance": "observer",
                "influence_weight": 2.5,
            }
        elif entity_type in ["professor", "expert", "official"]:
            # Experts/professors: work + evening activity, moderate frequency
            return {
                "activity_level": 0.4,
                "posts_per_hour": 0.3,
                "comments_per_hour": 0.5,
                "active_hours": list(range(8, 22)),  # 8:00-21:59
                "response_delay_min": 15,
                "response_delay_max": 90,
                "sentiment_bias": 0.0,
                "stance": "neutral",
                "influence_weight": 2.0,
            }
        elif entity_type in ["student"]:
            # Students: mainly evening, high frequency
            return {
                "activity_level": 0.8,
                "posts_per_hour": 0.6,
                "comments_per_hour": 1.5,
                "active_hours": [8, 9, 10, 11, 12, 13, 18, 19, 20, 21, 22, 23],  # Morning + evening
                "response_delay_min": 1,
                "response_delay_max": 15,
                "sentiment_bias": 0.0,
                "stance": "neutral",
                "influence_weight": 0.8,
            }
        elif entity_type in ["alumni"]:
            # Alumni: mainly evening
            return {
                "activity_level": 0.6,
                "posts_per_hour": 0.4,
                "comments_per_hour": 0.8,
                "active_hours": [12, 13, 19, 20, 21, 22, 23],  # Lunch break + evening
                "response_delay_min": 5,
                "response_delay_max": 30,
                "sentiment_bias": 0.0,
                "stance": "neutral",
                "influence_weight": 1.0,
            }
        else:
            # General public: evening peak
            return {
                "activity_level": 0.7,
                "posts_per_hour": 0.5,
                "comments_per_hour": 1.2,
                "active_hours": [9, 10, 11, 12, 13, 18, 19, 20, 21, 22, 23],  # Daytime + evening
                "response_delay_min": 2,
                "response_delay_max": 20,
                "sentiment_bias": 0.0,
                "stance": "neutral",
                "influence_weight": 1.0,
            }
