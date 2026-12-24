# SPD Model Injector

SPD Model Injector is a Windows desktop tool for editing embedded SPICE models, ports and PowerDC settings in Cadence `.spd` files.

The app scans `.PartialCkt` / `.EndPartialCkt` blocks, lets you select a component, and replaces that component's existing PartialCkt body with a prepared SPICE model body. It locates sections in a read-only memory map and decodes the relevant records. Exports use streaming I/O to write a new file in chunks.

## Features

- Load large text-format PowerSI `.spd` files.
- Copy selected stackup, channel activation, component models, and Ports from another SPD, with compatibility checks before saving.
- List `.PartialCkt` components with detected `ExtNode` port counts.
- Export an existing embedded SPICE model to a standalone `.mod` file.
- Show RefDes records for all selected components from `.Connect` lines.
- Inspect and edit `.NetList` channel activation (`PWR`, `GND`, `Signal`, and `.DiffChannels` pairs) in the `CHANNEL LIST` panel beside `REFDES LIST`, with search filtering, context-menu Activate/Deactivate All, `PWR` ↔ `Signal` reassignment, and differential pair grouping/ungrouping.
- Display RefDes activation status as `Automatic`, `Enabled`, `Disabled`, or `Unknown`.
- Export all RefDes records to an Excel `.xlsx` file with component, RefDes name, activation status, and representative NET name (recognizing power NETs on 2-pin decaps regardless of whether pin 1 or pin 2 is wired to ground).
- Paste or drag-and-drop `.mod` / `.txt` SPICE model text.
- Select multiple PartialCkt components with `Ctrl`/`Shift` and assign one model to all selected targets.
- Index a local model folder and search file/folder names, subcircuit names, and comments directly above the model editor.
- Parse `.SUBCKT` headers, including `+` continuation lines.
- Map model ports to the selected PartialCkt `ExtNode` order.
- Preserve vendor comment lines before `.SUBCKT`.
- Remove `.SUBCKT` and `.ENDS` wrapper lines before injection.
- Replace the existing PartialCkt body and export to a new SPD path.
- Right-click a PartialCkt component to clone it (without cloning RefDes instances) or rename it; exports preserve `.Part` continuation lines and update `.Connect` references.
- Select multiple Power channels, queue PowerSI ports for Component→RefDes tree rows, and merge every matching Package.Node pin into each terminal.
- Inspect existing and pending Ports, change activation with checkboxes, and queue Port deletion or restoration before export.
- Queue PowerDC DC settings (`Voltage` and pairing `GroundNet`) per Power NET channel, with search, multi-selection, and voltage auto-fill from the NET name.
- Change the properties of VRMs and Sinks already defined in the SPD (`NominalVoltage`, `SenseVoltage`, `OutputCurrent`, `Current`, `Model`, ...) for many rows at once, with search and multi-selection.
- Add, edit and delete PowerDC resistance measurements, including component pins and DC-R limits.
- Write output as UTF-8 with LF line endings.

## Add resistance measurements by active PWR channel (0.15.0)

1. Check the active PWR channels in **Model & RefDes → CHANNEL LIST**. The batch includes all active PWR channels, even those hidden by a search. Pending channel and component changes apply.
2. Open **Resistance Measurements → Add by PWR…**. Choose the **Source (+)** and **Destination (−)** components once. Leave both **RefDes** fields at **All connected** or choose a specific instance on either side.
3. Review the matching RefDes and pin counts for each channel. Each distinct source and destination pair on the same NET creates one **Partial** measurement using all its pins on that NET. The app skips missing connections and pairs that would connect a RefDes to itself.
4. Set the shared model, switches and optional DC-R limit. **Add** shows the number of new rows. Review the selected rows, then use **Export New SPD**.

The preview skips saved and pending measurements that already cover all pins in the same direction. Select **Include existing connections with new names** to add another set without changing those rows. Large batches (10,000 measurements or 500,000 pin mappings and above) require confirmation. Choose a specific RefDes to reduce the count.

## Large SPD files (0.14.1)

- The status bar reports the current scan, validation or write stage. Byte counts refer to the source file for that stage.
- Resistance Measurements draws only the visible cells. Search, sort and multi-row operations keep the original row identities even when names repeat.
- RefDes status edits preserve the additional binary Usage flag that Cadence can add on save. Unsupported combinations stay Unknown and are protected from status changes.
- Component renames and clones check for conflicting part names, including parts without an embedded model.

## Resistance Measurements (0.14.0)

The **Resistance Measurements** tab edits the settings saved by PowerDC under **Resistance Measurement Generation → Resistance Analysis Setup → Set up Resistance Measurements**.

1. Load an SPD and open **Resistance Measurements**. Use `Ctrl+F` to find a name, RefDes, NET, type or model. Click a column heading to sort.
2. Choose **Add…** or double-click a row. Select **Partial** or **Loop** and choose the positive and negative RefDes and NET. For example, a partial measurement can connect U1 and U2 on VDD. A loop can use VDD and GND on U2 with **Short VRM** enabled.
3. Leave **Pins** empty for all pins on the chosen NET. Use **Select…** to search the pins on that component or type their names separated by commas or spaces. For a new measurement, a blank name generates one from the terminals.
4. Set **Model**, **Enabled**, **Short VRM**, **Other Component** and **DC-R Spec (Ω)** as needed. A blank single-row limit removes it. Zero is an explicit limit. For example, enter `0.002` for 2 mΩ.
5. Use **Export New SPD** to save the pending changes together with other tab edits. Open the output in PowerDC to review the measurements before running the analysis.

| Model | Results for M positive pins and N negative pins |
| --- | --- |
| Lumped to Lumped | One value between the two sets of pins |
| Lumped to Multiple | N values, one per negative pin |
| Multiple to Lumped | M values, one per positive pin |
| Multiple to Multiple | M × N values, one per pin pair |

Use `Ctrl` or `Shift` to select several rows. **Edit Selected…** keeps each name and pin mapping. **Keep each** and a blank batch limit preserve existing values. Select **Remove DC-R limits** to clear them. **Delete Selected** stages removal. **Revert Selected** undoes changes to the selected rows. **Clear Pending** resets this tab. Repeated names in the source are tracked by row. Added and renamed rows must have unique names.

Existing PowerDC modes are preserved unless **Enable Resistance Measurement mode on export** is checked. For a board without a PowerDC section, the first addition creates one in resistance mode when there is a safe NetList boundary. The tab warns about inactive NETs on selected or pending enabled measurements. Check their activation in **Model & RefDes → CHANNEL LIST**.

New terminals use the board's `.Connect` pin mappings. For custom mappings such as manual nodes, the editor preserves the original pin data and allows property edits or deletion. Change those connections in PowerDC. If a section is incomplete or ambiguous, resistance editing stops to protect adjacent data.

## Channel Activation, Grouping, and Differential Pairs (0.13.0)

The `CHANNEL LIST` panel beside `REFDES LIST` in `Model & RefDes` mirrors PowerSI's Net Manager grouping:

- Channels from `.NetList` are grouped under `PWR` (`PowerNets`), `GND` (`GroundNets`), and `Signal` (plus any custom groups present in the SPD). Differential pairs from `.DiffChannels` appear under `Signal` as `[Diff] <NetA> / <NetB>` with both member nets beneath them.
- Search filters by channel name or differential pair name (matching either member shows the pair and both legs).
- Checkboxes toggle channel activation (`::Unselected`) per net, per differential pair, or per group (visible items only when filtered). When multiple rows are selected, clicking a selected row's checkbox updates all selected rows together while keeping the selection.
- Right-click the channel list for **Activate/Deactivate All** (or **Visible** when filtered), **Activate/Deactivate Group**, **Activate/Deactivate Selected**, **Move to PWR** / **Move to Signal**, **Pair as Differential** (when two unpaired Signal channels are selected), **Ungroup Differential**, and **Revert Channel Changes**.
- Moving a `PWR` channel to `Signal` strips PowerDC `Voltage`/`GroundNet` attributes and updates the `-> PowerNets` group leader automatically; moving a paired Signal channel to `PWR` ungroups its differential pair.

## Copy settings from another SPD (0.12.0)

Version 0.11.1 accepts NET names beginning with `+` (for example `+3_3V` and `+5V`) and copies direct layer `Permittivity` / `LossTangent` values as well as material references.

1. Load the **new board drawing** as the target SPD.
2. Choose **File > Copy Settings from SPD...**, then browse to the previous SPD containing the settings.
3. Check the categories to copy and choose **Validate & Copy...**. Save to a path different from both inputs.
4. Load the saved SPD to continue editing it. Both input files remain unchanged.

| Checkbox | Copied settings | Preserved target data |
| --- | --- | --- |
| Layer Stackup | Thickness, material/dielectric material, permittivity/loss tangent, width, trace angle, and referenced inline material definitions | Shapes, patch geometry, colors, hole thresholds, and unrelated material definitions |
| Channel Activation | Selected/unselected state of every named NET, including inactive and ordinary signal NETs | NET order, colors, DC voltage/pairing, and other flags |
| Component Models | Embedded SPICE bodies for exact component-name matches | Target RefDes assignments, model activation (`Usage`), geometry, and target-only components |
| Ports | Source Port names, activation, header properties, and terminal selections replace the target Port list | Target board geometry and connections |

Compatibility depends on the selected categories.

- **Layer Stackup** requires matching layer names, types, and order. Values such as thickness and material may differ.
- **Channel Activation** requires matching names, counts, and group membership across all named NETs.
- **Component Models** matches existing components by exact name. Matching pin names retain their connections even if `ExtNode` order changes; the remaining renamed pins map in their listed order through the SPICE importer. Different pin counts or unsafe pin mapping stop the copy. The result reports source-only components and empty source models as skipped. Model-only copy works across different layer stacks, NET lists, and RefDes lists.
- **Ports** rebuilds a generated Port whose two terminals use all pins of their respective NETs on one source RefDes. It uses the current pins on those two NETs for the matching target RefDes. Manual Ports and Ports with a subset of pins map each selected terminal pin by RefDes, pin, and NET. Missing or ambiguous matches stop the copy.

A failed compatibility check stops the entire copy and displays a warning before writing. The app checks both input files again before saving the result atomically. A failed validation or write preserves an existing destination. Large board geometry is streamed, and the copy runs in the background. To include workspace edits, use **Export New SPD** and load the exported file as the target first.

Stackup copy supports the conventional single-stack PowerSI text format and inline material families, including temperature variants. An external material fallback requires the same absolute material-library reference in both files. Model copy requires embedded SPICE and rejects external `.include` or `.lib` dependencies. Port copy requires identifiable Package.Node and RefDes pins. Reactivating a NET cannot recover geometry previously removed by PowerSI. Check the saved file in PowerSI before simulation.

## Extract an embedded SPICE model (0.10.0)

1. Load the SPD and select **one** existing component in `Model & RefDes`.
2. Click `Export Original SPICE...` below the component list, in the `Model` menu, or in the component's right-click menu.
3. Choose the `.mod` filename and save. The source SPD stays unchanged.

The export reads the model stored in the source SPD. Pending editor changes are excluded; renamed components use their original name. New clones must be exported to a new SPD and reloaded before extraction. Select and export each model separately when several are needed.

The file contains `.SUBCKT` / `.ENDS` wrappers with the SPD's ordered `ExtNode` pins. Body comments, node names, elements, and values are preserved, with UTF-8 encoding and LF line endings. Names containing punctuation are converted to letters, digits, and underscores for the subcircuit identifier; names beginning with a digit receive an `SPD_` prefix. The original component name is recorded in a comment. The vendor's original subcircuit name and pre-injection pin names cannot be recovered from an SPD that no longer contains them.

Empty/comment-only models, malformed boundaries or pins, invalid UTF-8, and files changed since loading are rejected. Saving over the source SPD is blocked; a failed write preserves an existing destination. External `.include` / `.lib` references are preserved but their dependencies are not copied. Check those paths before simulation. Extraction preserves embedded element syntax; the existing importer still enforces its supported SPICE dialect.

## Model assignment (0.9.2)

Use `Ctrl`-click for individual components or `Shift`-click for a range. Then import/drop a model file, load a Model Library result, or paste a full `.SUBCKT` model and choose `Validate/Convert`. Each selected component receives its own port mapping in its `ExtNode` order. Every target must pass validation before any of the selected replacements are changed; a port-count mismatch rejects the whole batch.

While multiple components are selected, manual editor changes are applied only when you choose `Validate/Convert`. A prepared PartialCkt body without a `.SUBCKT` header can be applied together only when the targets have identical ordered `ExtNode` lists. Use the full model when target node names differ. The editor previews one selected component, and `Revert` restores the selected targets. Filtered-out components are excluded from the selection.

In 0.9.4, `REFDES LIST` shows the combined RefDes records of all selected components, with a component count and total record count. The list follows selection and search changes, and stays combined after activation-status edits, component reassignment, and undo.

## Model Library (0.9.0)

In 0.9.2, drag the horizontal dividers above Output and between Model Library and Model Editor to adjust their heights. Output resizing works in all four workspaces. The title bar shows the successfully loaded SPD filename, for example `SPD Model Injector 0.9.2 - board.spd`; failed loads keep the current filename.

Version 0.9.1 uses a charcoal workspace inspired by [Adobe Spectrum's background layers](https://spectrum.adobe.com/foundations/color/background-layers): distinct Model Target, Model Library, and Model Editor panels, clearer table headers and selections, blue focus/primary actions, and a compact Output panel. The same palette is applied to all four workspaces, with visible disabled controls and existing status colors.

1. Choose `Model > Model Library > Index Model Folder...`, select the parent of your manufacturer/part-number folders, then choose where to save the `.sqlite` index. Subfolders are included; indexing runs in the background.
2. Search above the model editor using a part number, manufacturer, package size, capacitance, or several terms together (for example `Murata 0402 100nF`). Every term must match. Searches ignore case and recognize equivalent capacitance units such as `0.1 uF`, `100 nF`, and `100000 pF`, including `µF`/`μF`.
3. Select the target PartialCkt and double-click a result, press Enter in the search field, or click `Load Selected`. The app reads the current source model and uses the same port validation/conversion as file import. Hover over the result to inspect its path and comments. The first 200 matches are shown; refine the search to narrow the list.

The `Model Library` menu also provides:

- `Open Model Index...`: load an existing index. The last successfully opened/saved index is restored on the next launch.
- `Save Model Index As...`: save a copy elsewhere and switch to it. The original index remains available.
- `Update Model Index`: rescan the original folder, incorporating added, changed, and deleted files. If that folder has moved, choose its new location when prompted.
- `Cancel Library Operation`: stop the current index, open, or save operation. Failed/cancelled operations leave the previous index intact.

Opening, restoring, and saving indexes also run in the background so large libraries do not block the interface.

Indexes can be saved beside a writable executable or in any writable folder. A user documents folder is the default; installed applications under `Program Files` may not be writable. Avoid the application's `_internal` folder, which the installer replaces during upgrades. The index stores model paths and searchable metadata, **not copies of the source models**. Keep the model folder available to load a result. If using the index on another PC or after moving the models, use `Update Model Index` to select the new root when the old root is unavailable. Index files contain local paths and vendor comments; share them only when appropriate.

Supported candidates are `.mod`, `.lib`, `.cir`, `.sp`, `.spi`, `.spice`, `.ckt`, `.net`, `.txt`, and `.inc` files containing a `.SUBCKT` header. PDF datasheets, archives, binaries, symlink/junction directories, and files larger than 8 MiB are excluded. Full-line and inline SPICE comments are searched; datasheet OCR and ZIP extraction are not included. A match in the library does not guarantee that the existing SPICE converter supports its dialect; unsupported/multiple subcircuits still fail validation before the editor is replaced. Updates are explicit, rather than a continuous folder watcher.

## Generate Port

The top tabs are `Model & RefDes`, `Port Generation`, `DC Setting`, `VRM/Sink Setting` and `Resistance Measurements`. In `Port Generation`, select one or more Power channels on the left, expand the Component → RefDes tree, select the required RefDes rows and choose `Generate Port`. When `DGND` is available it is used automatically. Otherwise, choose a reference NET. The right side lists existing and pending Ports with pin counts, activation checkboxes and deletion or restore controls. `Export New SPD` applies the queued changes to a new file.

`Ctrl+F` focuses search in the current tab. In `Model & RefDes` it searches components by default, or channels when the Channel List has focus. Power NET search keeps checked targets when filtering. The summary includes hidden checked items. Clear the search to see all NETs again. Loading a new SPD resets the search.

Files without Ports are supported: export creates a `.Port`/`.EndPort` section at the reserved Port location, or before the valid `.NetList` section if no reserved location exists. Malformed or multiple Port sections remain blocked. Select the SITE0/SITE1 child rows under DUT after checking their Power NETs.

## DC Setting (0.7.0)

The `DC Setting` tab lists active and inactive `PowerNets` entries with their current `Voltage` and `GroundNet`. Filter the list and select rows with `Ctrl`/`Shift` or `Ctrl+A`. Enter a `Pairing P/G NET` (defaults to `DGND` when present) and `Volt (V)`, then choose `Apply to Selected`. `Auto-fill Selected` infers voltage from NET names such as `VDD085` (0.85 V), `1V8` (1.8 V), `+3_3V` (3.3 V) or `-12V` (−12 V). The fallback is 1 V. Review pending values before export. Revert the DC setting first if you need to deactivate the NET.

On export each queued NET line gains `Voltage = <V> GroundNet = <NET>`, replacing any previous values, exactly as PowerDC writes them:

```text
	ADC_VDDI_TRIP0/0 Color = BLUE Voltage = 0.95 GroundNet = DGND
```

Applying a setting to an inactive (`::Unselected`) NET also activates it, because PowerDC only simulates active nets. The pairing NET must be an active NET in `.NetList`. Nothing else in the file is touched; the NetList is neither reordered nor re-flagged. Files saved by PowerDC (`||DropShape` flags on NET and group tokens) are now parsed correctly, so their Power NETs and `DGND` are available in `Port Generation` and `DC Setting`.

## VRM/Sink Setting (0.8.0)

The `VRM/Sink Setting` tab edits the VRMs and Sinks that PowerDC has already saved into the SPD. Every `.VRM` / `.Sink` block is listed with its type, name, and the `Key = Value` properties found on its header line (`NominalVoltage`, `SenseVoltage`, `OutputCurrent` for VRMs; `NominalVoltage`, `Current`, `Model`, `PFMode`, `PinEqualCurrent` for Sinks). Search filters by type or name, and rows support multi-selection (`Ctrl`/`Shift`-click, or `Ctrl+A` on the filtered list). Pick a `Property`, enter the new `Value`, then `Apply to Selected` to queue it for every selected visible row; rows that do not carry the chosen property are skipped, and values identical to the file are not queued. Repeat with another property to change several at once. Pending rows are highlighted and can be reverted or cleared before export.

On export only the value token of each queued property is replaced on the header line; the pin mappings inside the block and everything else in the file are untouched:

```text
.VRM NominalVoltage = 0.9 SenseVoltage = 0.9 OutputCurrent = 1 Name = "VRM_LGA_ADC_VDD_CPU/0_DGND"
.Sink NominalVoltage = 0.9 Current = 2.5 Model = 2 PFMode = 2 PinEqualCurrent = 1 Name = "SINK_SITE1_ADC_VDD_CPU/1_DGND"
```

The tab only changes properties that already exist on the header; it does not create VRMs or Sinks. Use PowerDC to define them first, save the SPD, and load that file here.

## Export and workspace safety (0.5.0)

- Repeated exports retain staged model, RefDes, channel, Port, DC, VRM/Sink and resistance changes against the original source. Load a new SPD to start a new workspace.
- A failed load preserves the current workspace. Editing and closing are blocked while a scan or export is running.
- Export checks that the source file still matches its scanned file identity, size, and modification time. Reload the file if it was changed outside the app.
- Output is written to a temporary file in the destination folder and replaces the destination only after a successful write. Failed writes preserve an existing output file.
- Missing or nested `.PartialCkt` end markers are rejected. Full `.SUBCKT` text pasted into the editor is converted before export.
- SPICE conversion changes supported node fields only, preserving element names and values. Supported directives such as `.PARAM` and `.MODEL` after `.ENDS` are retained. Empty subcircuits, missing or mismatched `.ENDS`, node collisions, parameterized headers and ambiguous elements are rejected. Complex vendor dialects may need a prepared PartialCkt body.

## Port Mapping Rule

Model ports are mapped by order:

```text
.PartialCkt C1 ExtNode =  1 2
.SUBCKT CAP Port1 Port2
```

`Port1` maps to `1`, and `Port2` maps to `2`.

For non-numeric SPD nodes:

```text
.PartialCkt U1 ExtNode =  LGA_A1 LGA_A2
+ LGA_A3 LGA_A4
.SUBCKT DEVICE P01 P02 P03 P04
```

`P01..P04` map to `LGA_A1..LGA_A4`. Export is blocked if the model port count and PartialCkt `ExtNode` count do not match.

## Development

Requirements:

- Python 3.12
- PySide6
- openpyxl
- pytest
- PyInstaller

Run tests:

```powershell
python -m pip install -e .
python -m pytest
```

Run the app:

```powershell
python -m spd_model_injector.app
```

Build the executable:

```powershell
.\scripts\build.ps1
```

The script builds with PyInstaller. If Inno Setup's `iscc` command is installed, it also creates a setup executable.

The application icon (a SPICE model being injected into a PowerSI board) is drawn in `packaging/icon.svg`. After editing it, regenerate the shipped `app.ico`/`app.png` with:

```powershell
python scripts/make_icon.py
```

## Repository Safety

Large board files and vendor model files can contain sensitive design data, so `*.spd` and `*.mod` are ignored by default. Keep sample boards outside Git history and attach release artifacts through GitHub Releases instead.
