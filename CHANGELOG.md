# Changelog

## 0.11.0

- Show import progress of PMX models in the 3D viewport.
- Speed up imports for projects that reuse PMX files or contain many rigid bodies and joints.
- Simplified UI of **Create PMM**, by moving options to the file browser.

## 0.10.1

- Simplified the NineSync sidebar by showing sync controls only after import.
- Added a confirmation popup that flags missing files and issues in the saved project before import.
- Fixed accessory sync for PMM files with garbled names in the accessory name table.

## 0.10.0

- With **Use SDEF** enabled, One-Click Setup applies the model’s skinning settings.
- Improved Rigify remapping for split spines, eye roll, and keyed IK/FK switches.
- Added wrist IK baking for compatible ArmIKPlus rigs. Improved the optional leg IK bake for deep knee bends and separate foot and toe switches.
- Added read-only sync for MMDX12 Studio (`.mmdxproj`), nanoem (`.nmm`, `.nma`), and MikuMikuStudio PMM `0002` and `0003` files with recognized footers.

## 0.9.3

- Fixed bones staying in the rest pose on models whose PMX repeats bone names (such as rigs built with NEO).

## 0.9.2

- Added One-Click Setup. Syncing PMM's automatically imports the PMM's models and links them.

## 0.9.1

- The interface, tooltips and messages can now be translated through Blender's language settings.

## 0.9.0

- Back-end improvements to integration, preferences, logging, and diagnostics
- Optimizations to PMM parsing, animation conversion, dependency evaluation, caching, and incremental synchronization.
- A model bound to another model now resyncs when that model's motion changes.

## 0.8.3

- Rigify Remap is now a dropdown that recognises MMD-compatibility rigs, with a separate Clip selector under it.
- Reworked Rigify retargeting algorithm, using empty and constraint baking.

## 0.8.2

- Bake MMD bone morphs into bone keyframes and sync outside-parent bindings within and between models.
- Improve leg IK and bone-bound camera accuracy.

## 0.8.1

- Optional MMD Leg IK switch under each PMX model. Replicates MMD's CCD IK algorithm and bake the movement of supporting FK chain.

## 0.8.0

- Support Rigify rigs converted with MMD Tools Append. PMM motion is baked onto the Rigify controls, following each limb's IK/FK switch.

## 0.7.0

- Sync IK toggle keyframes, using Blender IK contrainsts
- Cut bone, morph and model names to fit byte-limits when creating PMM.
- Sync Now is one undo step, also when cancelled or failed partway.

## 0.6.0

- Known limits of MMDBridge Physics: the baked VMD is not retimed to the scene frame rate, so set MMDBridge's export FPS to the scene's.
- Preview warns when the PMM keys bones that the PMX hides.
- Create PMM writes timeline markers as keyframes on a hidden "Markers" accessory.
- Clean up N-panel elements

## 0.5.0

- Camera and light are change-aware.
- Keyframes for model visibility are synced in Blender.
- Rearrange UI elements in the N-panel

## 0.4.0

- Change detection: Sync Now imports only what changed. Each model's bone and morph keys are checked separately, so a morph edit leaves the Motion Clip alone and an edit to another model imports nothing here. Clips edited in Blender are kept while the PMM is unchanged.
- Preview: a window listing the PMX models that changed, before and after, with the changed bones and morphs named and unchanged models at the bottom.
  - PMM Motion Inspector, below Options: source counts and frame ranges, target mapping, motion that cannot reach the rig, and Force Resync.

## 0.3.0

- Create MMD Project panel: build a PMM from Blender, with the chosen mmd_tools models, their bone, morph and camera animation, and the scene frame range. Spawn MMD Camera adds the camera rig to export, and Link to Syncer optionally sets the new PMM as the Syncer's.
- Props (.x): write mesh objects as accessories in the PMM, with their position, rotation, scale and visibility keys and a colour palette per material. Needs no FX.
- Clean MMD Labels: point the project at a labelled copy of each PMX, so MMD shows readable names. The original PMX is untouched.
- Convert root motion: a button on each model that moves root empty motion onto its parent bones.

## 0.2.0

- Accessories (.x) and MME effects (.fx) are handled by the separate add-on NineSync: FX Importer.
- Added the hook registry (`post_sync`, `clean`, `report`) and a notice when a PMM has accessories and FX is missing.
- Clean dialog shows "Accessories & effects" only when FX is installed.
- Stale settings check now tests a core field.
- Camera scale warning: "Import at Scale 1.0 From Now On" presets mmd_tools importers and shares the value with FX.
