"""Small filesystem primitives shared by stateful readers and writers."""


def file_identity(metadata):
    """Return the identity tuple used to detect a changed regular file."""
    return (metadata.st_dev, metadata.st_ino, metadata.st_size,
            metadata.st_mtime_ns, metadata.st_ctime_ns)
