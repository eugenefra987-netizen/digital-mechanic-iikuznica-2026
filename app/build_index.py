"""Build a private search index from the six supplied manuals."""

from app.main import INDEX_DIR, MANUALS_DIR
from app.rag import ManualIndex


if __name__ == "__main__":
    print(ManualIndex(MANUALS_DIR, INDEX_DIR).build())
