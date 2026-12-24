"""What an artefact or any member of its call cycle runs outside that cycle (issue #52): the members of a cycle do not
block one another. A pure function of a graph; needs no server."""
import pytest

# a -> b -> c -> a, each member also running something of its own; x runs w further down.
THREE = {"a": "bx", "b": "cy", "c": "az", "x": "w"}
# top -> (a <-> b) -> (c <-> d) -> l, and top also runs k.
TWO_RINGS = {"top": "ak", "a": "b", "b": "ac", "c": "d", "d": "cl"}


@pytest.mark.parametrize("graph, identity, outside", [
    ({}, "a", ""),
    ({"a": "bc", "b": "d"}, "a", "bc"),                 # no cycle: what it runs itself, nothing further down
    ({"s": "s"}, "s", ""),                              # self-recursion
    ({"s": "sx", "x": "y"}, "s", "x"),
    ({"a": "b", "b": "a"}, "a", ""),                    # mutual recursion
    ({"a": "b", "b": "ao"}, "a", "o"),                  # only the other member runs something outside
    ({"a": "b", "b": "ao"}, "b", "o"),
    (THREE, "a", "xyz"),
    (THREE, "b", "xyz"),
    (THREE, "c", "xyz"),
    (TWO_RINGS, "top", "ak"),                           # a caller of a cycle is not in it
    (TWO_RINGS, "a", "c"),                              # another cycle further down is outside
    (TWO_RINGS, "d", "l"),
])
def test_c2_run_outside_cycle_is_what_any_member_runs_but_the_members(graph, identity, outside):
    from migrt.core import run_plan

    found = run_plan.run_outside_cycle(identity, lambda of: frozenset(graph.get(of, "")))
    assert found == frozenset(outside) and isinstance(found, frozenset)
