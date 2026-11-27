"""Build a private search index from the six supplied manuals."""

from app.main import INDEX_DIR, MANUALS_DIR
from app.rag import ManualIndex
from app.figures import FigureIndex


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--figures-only", action="store_true", help="Build only the private figure catalogue")
    args = parser.parse_args()
    if not args.figures_only:
        print(ManualIndex(MANUALS_DIR, INDEX_DIR).build())
    print(FigureIndex(MANUALS_DIR, INDEX_DIR).build())
