"""When a plan allows fewer agents than the graph has, keep the best-connected entities.

The old code sorted on `e.edges`, a field EntityNode does not have, so every entity scored 0 and
the agents kept were whichever came first.
"""

from app.services.simulation_manager import cap_agents
from app.services.zep_entity_reader import EntityNode, FilteredEntities


def _node(name: str, edges: int) -> EntityNode:
    return EntityNode(
        uuid=name,
        name=name,
        labels=["Entity", "Company"],
        summary="",
        attributes={},
        related_edges=[{"fact": f"{name} fact {i}"} for i in range(edges)],
    )


def test_best_connected_entities_are_kept():
    nodes = [_node("Lone", 0), _node("Hub", 9), _node("Mid", 4), _node("Edge", 1)]
    filtered = FilteredEntities(entities=nodes, entity_types={"Company"}, total_count=4, filtered_count=4)

    cap_agents(filtered, 2)

    assert [e.name for e in filtered.entities] == ["Hub", "Mid"]
    assert filtered.filtered_count == 2


def test_under_the_limit_nothing_changes():
    nodes = [_node("A", 0), _node("B", 5)]
    filtered = FilteredEntities(entities=list(nodes), entity_types={"Company"}, total_count=2, filtered_count=2)

    cap_agents(filtered, 5)

    assert filtered.entities == nodes and filtered.filtered_count == 2
