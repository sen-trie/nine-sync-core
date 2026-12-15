# Tests

Run from the repo root. Automated checks use generated inputs and the checked-in PMM template. Each script reports failures and exits non-zero if any check fails.

| Script                         | Needs                                                  | Covers                                                                                                                                                                                                          |
| ------------------------------ | ------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `check_static.py`              | Python 3.11+                                           | import layers, no FX imports, version consistency, current copy, `hooks.py` byte identity                                                                                                                       |
| `t_i18n.py`                    | Python 3.11+                                           | the compiled UI dictionary parses, known locales, matching placeholders, catalogs excluded from the build |
| `t_setup_review.py` | Blender or `bpy` | Create PMM file browser options, marker export, PMM review without FX, excluded model slots, optional FX probe and accessory selections |
| `t_import_acceleration.py` | Blender or `bpy` | repeated PMX isolation, SDEF mode reuse and fallback, file changes, viewport preview timing, importer restoration, rigid body and joint copies |
| `t_registration.py`            | Blender or `bpy`                                       | core alone, FX alone, both, every load and unload order, reload cycles, nothing left behind                                                                                                                     |
| `t_integration_contract.py`    | Blender or `bpy`                                       | foreign-copy guard in both orders, aborted registration, preferences owner (standalone and a stand-in bundle), shared keys after File > Open, hook results, generator hooks and cancel, the internal-frame flag |
| `t_log_redaction.py`           | Blender or `bpy`                                       | home-folder redaction in the `NineSyncLog` text: separators, boundaries, case, fail-open, saved and reopened log, trim                                                                                          |
| `t_hook_contract.py`           | Blender or `bpy`                                       | registry behaviour, `sync()` order, `ctx` fields, retimed keys                                                                                                                                                  |
| `t_animation.py`               | Blender or `bpy`                                       | slotted actions, user-key snapshots, light keys, NLA cleanup                                                                                                                                                    |
| `t_sync_plan.py`               | Blender or `bpy`                                       | fingerprints, summaries, the plan decision table, records, preview errors, progress and driver exit paths, timings, parse reuse, digest and sampling parity, legacy records |
| `t_selective_sync.py`          | Blender or `bpy`                                       | display-track parsing, camera and light planned and imported independently (with stand-in importers), model visibility keys, NLA ownership and removal                                                          |
| `t_leg_ik.py`                  | `bpy`                                                  | signed interpolation bytes, free slerp, leg IK solve with model limits, append bones, bone-morph baking                                                                                                         |
| `t_review_fixes.py`            | Blender or `bpy`                                       | names cut as MMD cuts them, identical fast hashing and morph sampling, IK switch keys, carried bone names, additive accessories, import-format records, parse reuse, UV morph helpers, the undo step            |
| `t_export_fixes.py`            | Blender or `bpy`                                       | baked tracks retimed with cuts held, export merging NLA clips with the active action, initial keys, IDs put back, hidden bones holding one pose, morph un-bake thinning |
| `t_outside_parent.py`          | Blender or `bpy`                                       | outside-parent transitions on synthetic rigs |
| `t_project_readers.py`         | Blender or `bpy`                                       | generated Studio, nanoem and MikuMikuStudio projects and archive paths |
| `manual/check_install.py`      | Blender                                                | extension zip: install, enable, restart, preferences id, uninstall                                                                                                                                              |

FX is found through `NINESYNC_FX` or a sibling folder `nine-sync-fx` / `ninesync-fx`. Without it the registration test covers core alone. `check_static.py --require-fx` fails instead of skipping the comparison.

## Automated scripts

```
python tests/check_static.py
python tests/t_i18n.py
blender --background --factory-startup --python tests/t_setup_review.py
blender --background --factory-startup --python tests/t_import_acceleration.py
blender --background --factory-startup --python tests/t_registration.py
blender --background --factory-startup --python tests/t_hook_contract.py
blender --background --factory-startup --python tests/t_log_redaction.py
blender --background --factory-startup --python tests/t_animation.py
blender --background --factory-startup --python tests/t_leg_ik.py
blender --background --factory-startup --python tests/t_outside_parent.py
blender --background --factory-startup --python tests/t_integration_contract.py
blender --background --factory-startup --python tests/t_sync_plan.py
blender --background --factory-startup --python tests/t_selective_sync.py
blender --background --factory-startup --python tests/t_review_fixes.py
blender --background --factory-startup --python tests/t_project_readers.py
blender --background --factory-startup --python tests/t_export_fixes.py
```

With the wheel (`pip install bpy==5.3.0`, Python 3.13) use `python tests/t_registration.py` and so on. `tests/support.py` lowers `MIN_BLENDER` for older wheels. CI (`.github/workflows/ci.yml`) runs these on the wheel, which is not Blender 5.3.

## Extension installation check

Run with a Blender executable. The script builds Core from the checkout and uses a temporary Blender profile.

```sh
python tests/manual/check_install.py /path/to/blender
```

## Optional performance checks

Use `perf/run_bench.py` to compare extension builds in isolated Blender profiles. It launches `perf/bench_sync.py`. Use `perf/compare_output.py` to compare animation dumps.
