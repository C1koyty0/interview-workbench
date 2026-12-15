import argparse
from pathlib import Path
from . import build

parser = argparse.ArgumentParser()
parser.add_argument("directory", type=Path)
parser.add_argument("--database", type=Path, default=Path("local/knowledge.db"))
args = parser.parse_args()
print(build(args.directory, args.database))
