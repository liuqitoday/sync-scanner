"""Small pure predicates shared by workflows and storage adapters."""


def selected_sources(config, destinations):
    """Return configured sources referenced by the selected destinations."""
    names = {mapping["source"] for destination in destinations for mapping in destination["maps"]}
    return [source for source in config["sources"] if source["name"] in names]


def unchanged(info, row):
    """Compare a fresh scanner result with a stored metadata row."""
    return info.size == row["size"] and info.mtime_ns == row["mtime_ns"] and info.inode == row["inode"]
