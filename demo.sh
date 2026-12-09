#!/usr/bin/env bash
# AppPilot demo — builds a tiny test video, then drives it through the
# media and db harnesses exactly as an agent would (JSON everywhere).
set -e
cd "$(dirname "$0")"
WORK=demo-work
rm -rf "$WORK"
mkdir "$WORK"
cd "$WORK"
export APPPILOT_HOME="$PWD/.apppilot"

echo "== 1. Generate a 6-second test video with ffmpeg itself"
ffmpeg -y -v error -f lavfi -i testsrc=duration=6:size=640x360:rate=30 \
  -f lavfi -i sine=frequency=440:duration=6 -shortest \
  -c:v libx264 -c:a aac sample.mp4

echo "== 2. Open it in the media harness (session is remembered)"
python3 ../apppilot.py --json media open sample.mp4

echo "== 3. Trim a 2-second clip and grab a thumbnail"
python3 ../apppilot.py --json media trim 1 2 --out clip.mp4
python3 ../apppilot.py --json media thumbnail 1.5

echo "== 4. Measure loudness"
python3 ../apppilot.py --json media loudness

echo "== 5. Keep a tiny project database with the db harness"
python3 ../apppilot.py --json db open demo.db
python3 ../apppilot.py --json db exec "CREATE TABLE ideas (id INTEGER PRIMARY KEY, title TEXT)"
python3 ../apppilot.py --json db exec "INSERT INTO ideas (title) VALUES ('Ship the clip')"
python3 ../apppilot.py --json db query "SELECT * FROM ideas"

echo "== Done. Files produced:"
ls -la
