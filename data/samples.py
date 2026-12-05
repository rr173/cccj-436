"""Two locally constructible sample trains for verification."""

from __future__ import annotations


def _seats(cars, numbers, wheelchair=()):
    seat_set = [[car, number] for car in cars for number in numbers]
    wc = {str(n): True for n in wheelchair}
    return {"seat_set": seat_set, "wheelchair": wc}


def train_a():
    """Six stops; car 1 five seats, car 2 four seats; wheelchair seat in car 2."""
    c1 = [1, 2, 3, 4, 5]
    c2 = [1, 2, 3, 4]
    def g1():
        return _seats([1], c1) | {"seat_set": _seats([1], c1)["seat_set"] + _seats([2], c2)["seat_set"]}
    def graph():
        seat_set = [[1, n] for n in c1] + [[2, n] for n in c2]
        return {"seat_set": seat_set, "wheelchair": {"2": True}}
    stops = [
        {"seq": 1, "name": "Northgate", "seat_graph": graph()},
        {"seq": 2, "name": "Riverside", "seat_graph": graph()},
        {"seq": 3, "name": "Hillcrest", "seat_graph": graph()},
        {"seq": 4, "name": "Oakfield", "seat_graph": graph()},
        {"seq": 5, "name": "Lakeview", "seat_graph": graph()},
        {"seq": 6, "name": "Terminus", "seat_graph": _seats([1], [1])},
    ]
    passengers = [
        # Family of four, same car adjacent, O-Northgate D-Lakeview
        {"pid": "p1", "origin": 1, "dest": 5, "group": "family"},
        {"pid": "p2", "origin": 1, "dest": 5, "group": "family"},
        {"pid": "p3", "origin": 1, "dest": 5, "group": "family"},
        {"pid": "p4", "origin": 1, "dest": 5, "group": "family"},
        # Wheelchair pair (p5 wheelchair, p6 companion), Riverside-Terminus
        {"pid": "p5", "origin": 2, "dest": 6, "group": "wc", "wheelchair": True},
        {"pid": "p6", "origin": 2, "dest": 6, "group": "wc"},
        # A traveller boarding late, Hillcrest-Oakfield
        {"pid": "p7", "origin": 3, "dest": 4, "group": "solo"},
        # A pair sharing only part of a leg span
        {"pid": "p8", "origin": 1, "dest": 3, "group": "mates"},
        {"pid": "p9", "origin": 4, "dest": 6, "group": "mates"},
    ]
    return {
        "doc_id": "train-A",
        "label": "Train A (north line)",
        "stops": stops,
        "passengers": passengers,
        "seat_accepts": {"p1": [2, 3], "p2": [2, 3], "p3": [2, 3], "p4": [2, 3]},
        "groups": {"family": {"adjacent": True}, "wc": {"adjacent": True},
                   "mates": {"adjacent": True}, "solo": {"adjacent": False}},
        "current_stop": 1,
        "connection": {"train": "B1", "note": "Northgate -> Terminus"},
    }


def train_b():
    """Connecting train: tighter capacity, one car lost mid-journey."""
    stops = [
        {"seq": 1, "name": "Terminus", "seat_graph": _seats([3], [1, 2, 3, 4])},
        {"seq": 2, "name": "Eastport", "seat_graph": _seats([3], [1, 2, 3, 4])},
        {"seq": 3, "name": "Baytown", "seat_graph": _seats([3], [1, 2, 3])},
        {"seq": 4, "name": "Harbor", "seat_graph": _seats([3], [1, 2, 3])},
    ]
    passengers = [
        {"pid": "q1", "origin": 1, "dest": 4, "group": "couple"},
        {"pid": "q2", "origin": 1, "dest": 4, "group": "couple"},
        {"pid": "q3", "origin": 2, "dest": 4, "group": "q3"},
        {"pid": "q4", "origin": 1, "dest": 3, "group": "q4"},
    ]
    return {
        "doc_id": "train-B",
        "label": "Train B (coastal connection)",
        "stops": stops,
        "passengers": passengers,
        "seat_accepts": {"q1": [2], "q2": [2], "q3": [2]},
        "groups": {"couple": {"adjacent": True}, "q3": {"adjacent": False},
                   "q4": {"adjacent": False}},
        "current_stop": 1,
        "connection": {"train": "B2", "note": "local service"},
    }

DOCS = {"train-A": train_a, "train-B": train_b}
