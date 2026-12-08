# NineSync: PMM Bridge

Import and sync MikuMikuDance `.pmm` projects in Blender, including model animations, morphs, camera movement, lighting and audio. Sync again after editing your MMD project to update your Blender scene.

This repository is part of the [combined NineSync extension](https://github.com/sen-trie/nine-sync-release).

## Requirements

- Blender 5.3+
- [mmd_tools](https://extensions.blender.org/add-ons/mmd-tools/) 4.5.5+

## Installation

1. Install and enable **mmd_tools** in Blender.
2. Download the PMM Bridge extension ZIP from [Releases](https://github.com/sen-trie/nine-sync-core/releases).
3. In Blender, open **Edit > Preferences > Get Extensions**, select **Install from Disk**, and choose the ZIP.

## Getting started

1. In the **3D Viewport**, press **N** and open the **NineSync** tab.
2. Select your project and configure the model targets.
3. Click **Sync Now** to import or update animations.
4. Use **Preview** to review changes before syncing, or **PMM Motion Inspector** to see how motion is assigned.

**Sync Now** skips unchanged clips and generally preserves edits to those clips in Blender. Use **Force Resync** when you want to replace a clip with the MMD version.

### MMDX12 Studio projects

Open a Studio `.mmdxproj` with **One-Click Setup**. Keep its referenced VMD files next to the manifest and preserve the relative paths to model and audio files when moving the project. Each Studio model slot gets its own Blender target. Core syncs static and animated PMX and PMD prop placement, including parent switches, visibility and keyed material opacity. NineSync FX handles supported `.x` accessory tracks. Preview reports Studio channels that require the original editor. NineSync reads the project and its motion files without writing to them.

### nanoem projects

Open a nanoem `.nmm` or `.nma` with **One-Click Setup**. Keep the referenced models and motion files with an NMM project. NineSync extracts assets from an NMA into a project cache within Blender's user data directory. Model motion, the shared camera, global light and audio use the Core sync path. NineSync also reads the saved shared camera and light when the project has no keys for them. Orthographic framing uses Blender's render aspect and preserves artist scale animation. Supported `.x` accessories use NineSync FX.

For a PMM converted to NMM or NMA, enable **PMM Bone Visibility for nanoem** in **Options**, then run **Sync Now**. NineSync uses the source PMX to apply stock MMD's hidden FK playback rules. Keep the option off for native nanoem playback.

**Sync Model Constraints** imports outside-parent keys from NMD motion in the project or in a referenced motion file. Attachments follow the current target bone pose and release on the source model's unbound key. NineSync reports skipped bindings when it detects a bone dependency cycle.

### MikuMikuStudio PMM files

Standard PMM `0002` files use the native reader. NineSync opens `0002` and `0003` projects with a recognized MikuMikuStudio footer, restores Unicode model, bone and morph names, and imports supported negative-frame animation at its original timeline positions. Preview reports extension data that still requires MikuMikuStudio, including negative bone scale matrices and renderer settings.

### MMDModern projects

Open the main PMM to sync scene 1. To sync another scene, export it as a standalone PMM from MMDModern and open that file in NineSync.

## Reporting issues

Report bugs and request features in the [NineSync release tracker](https://github.com/sen-trie/nine-sync-release/issues/new/choose), which covers both the combined extension and the standalone add-ons.

## License

GPL-3.0-or-later. See `LICENSE`.
