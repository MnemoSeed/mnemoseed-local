# Neutral golden fixture

`neutral_fixture.build_fixture_home` builds a synthetic work home. Default
options at `FIXED_CLOCK` materialise the vector store from the committed binary
template `golden/chunks-lance-template/` and verify it against
`golden/chunks-lance-manifest.json`. Different clocks or options keep the
constructor path.

The template freezes only `chunks.lance/**` (including the storage marker) from
one closed constructor-only synthetic fixture built with the product constructors
at default options and `FIXED_CLOCK`, before any app boot, capture, or digest.
LanceDB generates random UUID fragment and transaction names on every fresh
build, so raw constructor bytes are not reproducible across builds; the
committed template and manifest pin one verified byte tree instead. Raw bytes
are stored as binary via `.gitattributes`.

The manifest lists sorted POSIX relative directories and files with byte length
and lowercase SHA-256. `tree_sha256` is the SHA-256 of the canonical JSON of
`{"dirs": ..., "files": ...}` (`ensure_ascii=True`, `sort_keys=True`,
`separators=(",", ":")`). Verification rejects symlinks, non-regular entries,
escapes, duplicates, extra or missing entries, and writes nothing. The golden
document records `template_sha256` alongside `fixture_sha256`. The generated
golden file and template manifest are stored with LF line endings through
`.gitattributes`.

## Committed golden document

`golden/offstate-golden-v1.json` holds synthetic data generated from the
neutral fixture at `FIXED_CLOCK`, not captured from real memory. It freezes the
request, canonical payload, payload SHA-256, writable state digest, coverage
SHA-256, exclusions, `fixture_sha256`, `template_sha256`, and the `head`
revision the document was cut at.

The tests verify the committed golden document by replay rather than by
regenerating it in place. They build the fixture from the committed template,
copy it to a fresh home, run the capture against that copy, and compare the
result with the committed payload, payload digest, writable state digest,
coverage digest, request, exclusions, fixture SHA-256, and template SHA-256.

`head` is provenance shape only. Tests require it to be a 40-hex revision
string and never require it to exist in the repository history. The golden
document was cut on a clean worktree before the branch was rebased and
squashed, so the recorded pre-capture SHA can be absent from the current
history while the fixture bytes and digests still replay exactly.

## Regenerating the template

Only regenerate deliberately; never silently replace the committed template or
regenerate after an app run. Run from the repository root:

```python
import sys
from pathlib import Path

sys.path.insert(0, "tests/test_eval_realcorpus_recall")
from neutral_fixture import export_chunks_lance_template

export_chunks_lance_template(
    Path(".eval-rigs/chunks-template-scratch"),
    Path("tests/test_eval_realcorpus_recall/golden/chunks-lance-template-new"),
    Path("tests/test_eval_realcorpus_recall/golden/chunks-lance-manifest-new.json"),
)
```

The helper refuses existing destinations, builds one isolated constructor home
with all connections closed, scans for host paths, credentials, sidecars,
symlinks, and non-regular entries, copies raw bytes, and writes the manifest.
Review the result before replacing the committed files; expect new native
LanceDB UUID names and a new `tree_sha256`.

## Checks

```powershell
$env:PYTHONUTF8='1'
.venv/Scripts/python.exe -m pytest -q tests/test_eval_realcorpus_recall/test_neutral_golden.py tests/test_eval_realcorpus_recall/test_neutral_digest.py
```

`test_golden_template_sha_matches` checks both the generated golden document
and the committed golden file against the template manifest.
`test_golden_default_reproduces_payload_and_digest` replays the committed golden
from a fresh fixture copy and compares every recorded field.
