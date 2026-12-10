# Maozao Hair Strand Tool

[English](README.md) | [繁體中文](README.zh-TW.md)

A Blender add-on for VRoid-style hair: build a **hairnet** that sets the shape and volume of the hair, draw strands straight onto it as flat ribbons, tune their width, shape and thickness, then split them into separate objects.

- Author: Taka
- Version: 0.28.0
- Requires: Blender 4.2 or newer (developed and tested on Blender 5.2)
- License: see [LICENSE](LICENSE). Free to use, including commercial work. Modifying the tool or selling it is not allowed.

## Installation

1. Download this repository and zip the `src/maozao_hair` folder as `maozao_hair.zip` (`blender_manifest.toml` must be directly inside the zip).
2. In Blender: Edit → Preferences → Get Extensions → top-right drop-down → **Install from Disk…**, then pick the zip.
3. Make sure it is enabled in the Installed list.
4. In the 3D Viewport press **N** and open the **Maozao Hair** tab.

When updating, save your file and fully restart Blender.

## Workflow

Only one step is expanded at a time: click a step's title to open it and the previous one collapses.

At the very top, the always-visible **Smooth** panel (on/off and Smoothness, plus whether hand-adjusted strands are smoothed too) applies to every strand until it is turned into an object.

| Step | What it does |
|---|---|
| Step 1: Hairnet | Add or pick a hairnet (a bird-cage mesh) and reshape it in Edit Mode. Every hairnet owns its own set of ribbons |
| Step 2: Width | Set the ribbon width by typing a value or sampling a hairnet edge, and shape it along the strand with a curve. Presets: Default, Straight Hair, Flat, Droplet, Spindle, Pointed Tip |
| Step 3: Draw Centerline | Draw a centerline on the hairnet and a ribbon that follows the surface is generated. Set rows per strand, width points, variation and smoothness |
| Step 4: Adjust Shape (optional) | Edit-Mode-like selection (click, Shift+click, box, A) to move centerlines or single vertices. Per-strand width and curve tabs |
| Step 5: Thickness | Thickness for all strands: edge thickness, cross-section shape, thinner at tip |
| Step 6: Adjust Thickness (optional) | Override the thickness settings for a single strand |
| Step 7: Apply Thickness | **Apply Thickness** turns the thickness on (Solidify modifier + vertex group), **Remove** takes it off, **Bake** makes it permanent |
| Step 8: Object | **Create as Group** picks some strands and turns them into one object; **Create as One** turns all strands into one object; **Separate All** makes one object per strand. A confirmation pops up first, because this cannot be reversed |

Thickness uses a Solidify modifier driven by a vertex group. Steps 5 and 6 only store the settings until you press **Apply Thickness** in Step 7.

## Good to know

- A button that is highlighted blue means its tool or edit state is running. Press it again to switch it off (or press Esc / right-click).
- The tools are interactive: Esc, Enter or right-click ends them; Alt, middle mouse and the wheel still navigate the view.
- Objects made with Create as Separate / Create as One become plain meshes and can never be edited with any earlier step (Steps 1–7) again, even if they came from the same hairnet. Finish your adjustments first.
- With only 3 width points the thickness shapes look identical; use Add Width Points to refine them.

## Reporting problems

Please open an issue on this repository with your Blender version and the steps to reproduce.
