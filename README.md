# Prism Paint for OrcaSlicer

Paint a gradient along a curved brush stroke or fill a surface with a blend that spreads from the point you click. Choose two to four physical filaments of the same material. Prism Paint saves the result as an editable 3MF copy with native surface paint.

![A curved Fade stroke on a sphere](Prism-Fade.png)

## Getting started

1. Download [prism_paint_any.py](https://github.com/tazhis/prism-paint/raw/refs/heads/main/prism_paint_any.py). In OrcaSlicer 2.5.3 or later, open **File → Plugins** and install the local Python file. Enable the plugin and restart OrcaSlicer if needed.
2. Save the original plate. In Prepare, add a printable object and at least two physical filament presets. Open **Prism Paint** and choose the model.
3. Select colors in order. Drag with **Fade** to follow a stroke, choose **Brush** for directional shading or **Fill model** for a full gradient. Shift-drag rotates the view. The mouse wheel zooms.
4. Use **Bucket** for an angular patch, a curved surface, a connected shell or an existing painted region. Adjust tolerance and toggle radial fade. Use **+ Region** for a different color sequence.
5. Choose **Save painted 3MF as…**. Open the displayed file as a project, then slice and check the preview, tool assignments and purge requirements before printing.

![Radial bucket fill](Prism-Bucket.png)

## Face Groups

1. Save the groups in Prism Groups. Open the same mesh in Prism Paint and select **Face Groups**.
2. Use **Reload groups** after editing the segmentation. If automatic detection is unavailable, choose **Import groups** and select the matching editable 3MF, .groups or .draft file. Changing the mesh can prevent a match.
3. Toggle **Show groups** to see the boundaries. Choose a gradient and click a group to paint all its faces, including hidden surfaces. The group tool respects locks. Use **+ Region** for another blend.
4. Choose **Save painted 3MF as…** to export the result with the group definitions.

## Color and compatibility

The preview approximates color. Mixed slots alternate physical filaments on whole layers. This affects all mixed colors in the copy. Opacity, orientation and layer height affect the print. More steps use more slots and can increase tool changes. Reduce steps if the project reaches 32 slots.

The editor supports up to 12 regions. Separate shared instances before painting. Detailed existing paint intersecting a brush boundary and projects with native gradient slots may need a clean working copy. Gray indicates areas outside your new selection.

Tested with the OrcaSlicer 2.5.3 Windows slicer and the Creator 5 profile. The UI was exercised in a browser test harness. Four-tool slicing passed for directional, curved and radial samples. Physical print quality and other operating systems remain unverified.

## Optional printer colors

Project mode works offline. **Read printer** is optional for Moonraker with AFC. Click it to locate the plugin storage folder. To opt in, put the base URL of your own trusted local Moonraker server in a file named `printer.txt` there. Do not include credentials. Allow network access to that server only if you want this feature and the host supports it.

On request the plugin reads the object list and AFC lane status. It does not send models, print jobs or temperature commands. Verify the tool assignments. Reading colors does not load material presets or change the physical printer.

## Credits and feedback

Published by [tazhis](https://github.com/tazhis). The 3MF and mixed-filament helpers were adapted from Four Color Gradient. Prism Paint is an independent community plugin. Report issues with your OrcaSlicer version, operating system, steps and a small non-sensitive test case. Remove private printer and project data before sharing.


## Dense models

Large meshes now load in batches with progress and a Cancel loading button. An estimate of available memory replaces the fixed one-million-triangle limit. While you orbit, the viewer displays sampled points and restores the full surface when you stop. Export keeps the original triangles. On models above 500,000 triangles the brush works at native face resolution without extra preview subdivisions.

The memory check uses available physical memory where supported and a browser memory estimate. On Windows the plugin reads the system memory counters with GlobalMemoryStatusEx. The estimate cannot guarantee that every file fits. Save the plate before loading a large object. Initial Orca export, some editing operations and final 3MF writing can still take time and cannot be cancelled from the loading panel.

Browser tests covered synthetic curved grids up to 10 million triangles. A separate 3MF round-trip test verified original geometry and unchanged unselected faces on a 1,048,576-triangle grid. These tests used a simulated host. Real-world performance depends on mesh complexity, available memory and the embedded browser.

## Color textures

1. Choose a **Pattern** in the Region section and select two to four compatible filaments. Keep **Gradient** for directional blends and Fade strokes.
2. Drag with **Brush**, click with **Bucket** or **Face Groups**, or choose **Fill model**. Add a region to use another pattern without changing the first one.
3. Adjust size in millimeters, density, strength and rotation. Lower strength favors the first color. Use **Shuffle** to try another arrangement or set a seed to repeat one. Rotating the camera leaves the pattern in place.
4. Save the 3MF copy and inspect it in Slice Preview. Surface colors are baked into the file. Pattern controls and seeds belong to the editing session.

Choose from Wood Grain, Marble, Sponge, Airbrush, Leopard, Camouflage, Splatter, Noise, Fabric, Halftone, Zebra and Lava. The pattern uses 3D coordinates and changes color only. Fine detail depends on the size of the mesh faces, the preview sampling resolution and the printer.

By default, textures use the selected physical colors. **Mix shades** adds intermediate whole-layer blends using Steps per pair. **Economy** disables intermediate shades, enlarges the pattern and smooths small flecks. Compare actual tool changes after slicing, since savings depend on the model and colors.

## Choosing where to save

Each 3MF export opens a Save As dialog. The starting folder is the project folder, or your home folder for an untitled plate. Click **Browse folder** to explore subfolders, use **Parent** to move up, or paste a full folder path. Choose a name and click **Save 3MF**. OrcaSlicer may ask for folder access. If needed, choose **Plugin folder** instead.

Prism adds the .3mf extension and protects existing files. Cancel or press Escape to return to editing.

## View controls and shortcuts

Prism Paint and Prism Groups use the same controls while the model view is active.

| Action | Mouse or keyboard |
| --- | --- |
| Rotate with any tool | Shift + left drag |
| Pan | Right or middle drag |
| Zoom | Scroll wheel or + / − |
| Reset 3D view | Home |
| Front view | F |
| Return to the default tool | Escape |
| Undo an edit | Ctrl+Z |
| Save a 3MF copy | Ctrl+S |

On macOS, use Command for Undo and Save. While editing a file name, the field keeps its own keyboard controls. Escape in the save dialog cancels the dialog.

Left drag uses the active painting tool. Escape returns to Orbit. Right drag now pans the view.

## Maintenance and licensing

Moonraker accepts an IPv6 address in brackets, for example `http://[::1]:7125`. Use only a printer you trust.

Run `python -m unittest discover -s tests` and `python tools/check_core.py` from the repository root. Each plugin remains a standalone script. Pass the path to the other plugin as an argument to the checker to compare the shared functions. Apply common fixes on both sides and verify the same digest before updating both copies of `tests/core.sha256`.

See [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md) for the MIT terms on original Prism code and exceptions for adapted material.
