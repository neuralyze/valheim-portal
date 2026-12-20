"""Connectivity of the declared journey, not proof of physical traversal."""


def require_connected_itinerary(doc: dict) -> None:
    attachment = doc.get('attachment') or {}
    root = attachment.get('node')
    links = {}

    def connect(a, b):
        links.setdefault(a, set()).add(b)
        links.setdefault(b, set()).add(a)

    roads = {}
    for edge in doc['road_edges']:
        a, b = edge.get('a'), edge.get('b')
        if a == b or a not in doc['nodes'] or b not in doc['nodes']:
            raise ValueError(f"north road {edge['id']}: invalid endpoints")
        roads[edge['id']] = (a, b)
        connect(a, b)
    if root not in links or not attachment.get('segment_id'):
        raise ValueError('north itinerary has no connected trunk attachment')

    # A voyage links its serving roads for travel only. Never feed these
    # edges to the walking-component or physical deck checks.
    paired = set()
    for pair in doc.get('transport', []):
        ends = []
        for tid in (pair['a'], pair['b']):
            if tid in paired:
                raise ValueError(f'north terminal {tid} belongs to multiple voyages')
            paired.add(tid)
            terminal = doc['terminals'][tid]
            road = roads[terminal['segment_id']]
            matches = [node for node in road if tuple(doc['nodes'][node]['xz']) == tuple(terminal['xz'])]
            if len(matches) != 1 or terminal.get('node_id', matches[0]) != matches[0]:
                raise ValueError(f'north terminal {tid} has no unique serving endpoint')
            ends.append(matches[0])
        connect(*ends)

    reached = {root}
    pending = [root]
    while pending:
        for node in links[pending.pop()]:
            if node not in reached:
                reached.add(node)
                pending.append(node)
    missing = [sid for sid, (a, _) in roads.items() if a not in reached]
    if missing:
        raise ValueError(f'{len(missing)} north roads disconnected from trunk: {missing}')
