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

For a one-time import, open **Advanced Options** in the import popup and uncheck **Link to Syncer**. This keeps your current Syncer project and model assignments. Choose **Create New** to avoid updating an existing rig, and turn off any camera, light or audio channels you want to keep unchanged.

### Multiple projects in one scene

Use **+** beside the active project to import another file. Click the filename to search and switch. Each project keeps its model assignments, clips, remaps, import options, sync records and accessory selections in the Blender file. The gear opens **Manage Projects**, where you can locate a moved file or unlink it. Unlinking keeps objects by default. Select **Delete linked objects** to preview which models and accessories will be deleted or kept.

Switching changes which settings you see. **Sync Now** applies only the active project. The timeline, camera, lighting and audio are shared scene outputs. Syncing can update those channels or a rig assigned to both projects. Use separate rigs and disable channels you want to preserve.

## Reporting issues

Report bugs and request features in the [NineSync release tracker](https://github.com/sen-trie/nine-sync-release/issues/new/choose), which covers both the combined extension and the standalone add-ons.

## License

GPL-3.0-or-later. See `LICENSE`.
