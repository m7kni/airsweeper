"""Select the same ParadeDB image from a pull or a saved CI archive."""

import subprocess

INDEX = "sha256:1dd713d6ea329e63ff60cff28c910162909aa59b4fc233b074bfeabd850fbf4c"
IMAGE = f"paradedb/paradedb@{INDEX}"

# docker manifest inspect -v paradedb/paradedb@<index>: the two Linux
# platform manifests and their config digests (classic Docker image IDs).
LOCAL_IDS = {
    INDEX,
    "sha256:b5568c2d4cf5d4634773a9b884a12502728906e8ba6a0dd5c4a4efa25fd8ee7a",
    "sha256:2657ef088754fd459838dd5b5e70b1c3458787b3a159d1ac3e0cacd2743a96f6",
    "sha256:acb08ed0684383eade6e6524b0dc081f6a04de4266d40c593d69572013854552",
    "sha256:57e5b344a4d656b3a653c606834d98f77ec52759fee7c4bf391982c81f855572",
}


def database_image() -> str:
    """Return an immutable run target even when docker load lost the repository digest."""
    try:
        cached = subprocess.check_output(
            ["docker", "image", "inspect", "--format", "{{.Id}}", "paradedb/paradedb:18-v0.28.0"],
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        ).strip()
    except subprocess.CalledProcessError:
        # A direct pull by digest need not create a tag.
        cached = ""
    return cached if cached in LOCAL_IDS else IMAGE


if __name__ == "__main__":
    print(database_image())
