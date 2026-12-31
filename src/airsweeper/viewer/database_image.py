"""Select the same ParadeDB image from a pull or a saved CI archive."""

import subprocess

INDEX = "sha256:b02c2d1c725da4332d2973e6db2494683686e850f400c1a0cea11eeea7054b37"
IMAGE = f"paradedb/paradedb@{INDEX}"

# docker manifest inspect -v paradedb/paradedb@<index>: the two Linux
# platform manifests and their config digests (classic Docker image IDs).
LOCAL_IDS = {
    INDEX,
    "sha256:850482019796adf13f2efe14c374b6963ebc19a1fddbc44b47bd960832e50f9b",
    "sha256:d30ac36a4f983170cf05da3a114d302e359ee5f45c28ff9ffb2c6963a29bf81b",
    "sha256:8a0ee226bcad3617b9691d0a05f3b15845b586b035d7a712a281d4cb4306b709",
    "sha256:93b2a388b7fd57906c244cc3f1ed1a0e92e14b3a143eb35c16547aa04197afd5",
}


def database_image() -> str:
    """Return an immutable run target even when docker load lost the repository digest."""
    try:
        cached = subprocess.check_output(
            ["docker", "image", "inspect", "--format", "{{.Id}}", "paradedb/paradedb:18-v0.28.4"],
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
