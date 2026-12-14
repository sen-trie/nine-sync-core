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
2. Under **NineSync: PMM Bridge**, click **Import Project** and select your project file.
3. In the popup, choose what to import and click **Import Project** to confirm.
4. Your MMD scene will appear in Blender, with the imported items listed in the **NineSync** sidebar.
5. After making and saving changes in MMD, return to Blender and click **Sync Now** to update the animations.

You can also use **Preview** to review changes before syncing or **PMM Motion Inspector** to see how motion is assigned.

## Reporting issues

Report bugs and request features in the [NineSync release tracker](https://github.com/sen-trie/nine-sync-release/issues/new/choose), which covers both the combined extension and the standalone add-ons.

## License

GPL-3.0-or-later. See `LICENSE`.
