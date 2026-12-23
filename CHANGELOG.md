# Changelog

All notable changes to OpenVDM are documented here, organized by release tag against the `master` branch.

---

## [2.18.0] – Unreleased

**Upgrading:**
- Optionally, copy the `rsyncTimeouts` block from `openvdm.yaml.dist` into your `openvdm.yaml` to change its limits; without it, the defaults below apply (#689, #711).
- If you use the GGA or Sprint parsers, copy `gga_parser.py.dist` and `sprint_parser.py.dist` in `server/plugins/parsers/` over your copies, for their lower memory use. A copy that isn't updated still works (#658).
- To use the new README layout, copy `server/etc/cruise_readme.md.j2.dist` over `server/etc/cruise_readme.md.j2` and `server/etc/lowering_readme.md.j2.dist` over `server/etc/lowering_readme.md.j2` (keep a copy first if you've changed yours), then run **Rebuild the Cruise README** and **Rebuild the Lowering README**. Re-run the installer, which adds `AddCharset UTF-8 .md` to the data directories' Apache settings, or add that line to each of their `<Directory>` blocks yourself and reload Apache. The installer doesn't replace a copy that exists, so an upgrade keeps the old layout until you do (#716).

### Changed
- **JavaScript packages:** jQuery 3.8.0 and Leaflet.TimeDimension 1.2.0 (the lowering and Data Dashboard maps' time slider). Chart.js 4.6 (from 3.7, which no longer gets fixes) and its zoom plugin 3.0, for the Data Dashboard and lowering charts. The zoom plugin no longer needs Hammer.js: pinch and pan use the browser's own pointer events (#720). Running OpenVDM's JavaScript tests now needs Node 22.22.2 or later (jsdom 31); production installs don't install jsdom (#719).
- **A new layout for the cruise and lowering READMEs:** the default templates now start with a contact line (the vessel's email; for a lowering, the vehicle's, or the vessel's without one), keep the details section, list the instruments (each collection system with its folder and description), and draw the directory as a tree in a code block, with each folder's and OpenVDM file's long name beside it. The cruise README's tree includes the lowerings' folder with the layout of a lowering's folder. The descriptions of extra directories and of the lowerings' folder and its collection systems come before the tree, which ends the README. Any template can draw a tree the same way: `render_readme()` gives it `directory_tree()`, which arranges entries by their `destDir`, at any depth, and the `tree_lines` filter, which draws them. The web server now tells browsers that `.md` files in the cruise data, PublicData and VisitorInformation directories are UTF-8, so the tree's lines, and any accented letters or symbols in descriptions, show correctly instead of as `â”œ` and the like (#716).
- **Worker messages use the install's names for cruises and lowerings:** an install that calls them something else, e.g. Voyage and Dive (#684), now sees those names in the workers' task steps (shown on the Configuration page after a task), failure reasons and OpenVDM messages too, e.g. "Verify voyage directory exists" and "Creating voyage directory failed". The workers fetch the names once per task job, and a transfer worker only when a message needs them; if the API can't be reached, the default names are used. Log messages still say cruise and lowering. A few step names now read "does not exist" instead of "does not exists" (#685). The README errors and the trackline hooks' per-lowering extra directory error use them too, and a lowering README that can't replace a file now names the lowering's directory and `loweringReadme`, not the cruise directory and `cruiseReadme` (#712).

### Fixed
- **The license link in the page footer** went to a page that doesn't exist; it now opens the MIT License in OpenVDM's repository (#723).
- **Test Setup passed a wildcard source with no matching directory:** for an rsync or SSH collection system transfer whose Source Directory ends in a wildcard, e.g. `/data/{cruiseID}*`, Test Setup and the source test at the start of each run only checked that the parent directory existed. Before a matching directory had been created, they passed and the transfer then failed with "No source directories found matching". They now list the parent and fail with "No directories matching wildcard pattern", as local, SMB and FTP sources already did (#725).
- **A wildcard source whose parent directory couldn't be listed failed as "No source directories found":** for an rsync or SSH collection system transfer whose Source Directory ends in a wildcard, e.g. `/data/{cruiseID}*`, a refused login, a missing parent directory or an unreachable server failed the transfer with "No source directories found matching", so it looked like the run's directory was missing. The transfer now fails with rsync's error, e.g. "Error listing /data to expand wildcard ODT2601*: rsync exited with code 5: @ERROR: auth failed on module data", as a source without a wildcard does (#736).
- **Stop and the time limits could wait forever for a process a transfer had started:** Stop, the listing time limit and the I/O timeout signalled only the command's own process (`sshpass`, rsync or rclone), then waited for its output. A process it had started, such as the `ssh` that rsync runs, could outlive it and keep that output open, so the transfer stayed Running. It took a command that didn't pass the signal on, which current rsync and sshpass do, but an older sshpass might not. Now the processes the command started are ended too (killed if still running 10 seconds after being asked to stop), and if something else still holds the output 5 seconds later, the transfer stops waiting for it. The command stays in the worker's process group, so Supervisor still ends it when it has to kill the worker (#732).
- **SMB transfers failed with "Unknown vers= option specified: None":** a collection system transfer from an SMB share, or a cruise data transfer to one, asks the server which SMB version to use a second time just before mounting the share. When the server didn't answer that time, the share was mounted without a version and the transfer failed with mount's error, hiding the real one. The transfer now fails with "Could not connect to SMB server: … — <error>", as Test Setup does. And when the server doesn't answer (a timeout, or an error such as `NT_STATUS_IO_TIMEOUT` or `NT_STATUS_HOST_UNREACHABLE`), the version check now tries once more after 5 seconds, in Test Setup, the test at the start of each run and the transfer, so a short network drop no longer fails the run. A refused login isn't tried again (#727).
- **Chart time labels zoomed in to under a second** showed the month where the minutes belong (e.g. 12:12:56.789 for 12:34:56.789 in December) in the Data Dashboard and lowering charts (#720).
- **The data dashboard worker killed for memory:** on a 2 GB server, the kernel killed it repeatedly while it built the sample data's dashboard. Measured on the sample data:
  - **Peak memory:** a 42 MB GPS (GGA) log took the worker to 528 MB. The GGA and Sprint parsers built a geopy `Point` for every position, row by row, to work out distances and speeds. They now compute them on whole columns, with the same formula and earth radius (`distances_nm()` in `openvdm_plugin.py`; identical results). That file now peaks at 296 MB, and parses in 3.6 s instead of 21 s.
  - **Memory between files:** the worker kept the memory its largest file had used for as long as it ran (about 180 MB). It now collects the garbage and gives freed memory back to the system after each file (glibc's `malloc_trim`), returning to about 100 MB.
  
  4 GB is still the minimum memory for OpenVDM (#657, #658).
- **A collection system transfer stuck listing its source:** listing an rsync or SSH source had no time limit, so a connection that stalled, or an `ssh` waiting for an answer it would never get, left the transfer Running until its worker was restarted, and Stop had no effect while it listed (#688 was one cause). Now:
  - the listing gives up when the source sends nothing for 5 minutes (rsync's `--timeout`), and an SSH listing when the connection can't be made in 30 s or answers none of ssh's keepalives for those 5 minutes (`ConnectTimeout`, `ServerAliveInterval` and `ServerAliveCountMax`, set from `ioTimeout`: a link that drops for a minute or two, such as a satellite link, can come back, and with `ioTimeout` 0 ssh sends no keepalives, #729);
  - a listing, the staleness check's re-listing and a wildcard source's listing of its parent directory included, that takes longer than an hour fails the transfer, saying so (#731);
  - Stop ends an rsync or SSH listing, as it does a local or SMB one (#473), and nothing is copied or deleted.
  
  The new `rsyncTimeouts` block in `openvdm.yaml` sets the limits (in seconds; 0 turns one off): `ioTimeout`, and `listingTimeLimit`, which you can raise for a source that legitimately takes longer to list (#689).
- **A transfer stuck in a copy that stalled:** rsync copies to or from another host had no time limit either, so a copy whose connection or other end stalled left the transfer Running until its worker was restarted. Stop didn't end it either: it was only checked when rsync printed something. Now, for collection system transfers from rsync and SSH sources, cruise data transfers to rsync servers and ship-to-shore transfers over SSH:
  - the copy fails when its rsync receives nothing for `rsyncTimeouts`' `ioTimeout` (5 minutes by default): rsync's `--timeout`, the listings' SSH connect and keepalive options (#729), and a check of what rsync has read, since `--timeout` alone doesn't end a copy *from* a host whose rsync has hung. The check uses `/proc`, so it works on the Linux servers OpenVDM is installed on. The transfer fails, and its next run copies the rest;
  - Stop is checked every second, so it ends a copy that has stalled.
  
  A slow copy that keeps receiving, e.g. a bandwidth-limited ship-to-shore transfer, or one going through many unchanged files, isn't affected, and a copy can take as long as it needs. Local, SMB and FTP-mount copies, and rclone's, have no new limit (#711).

## [2.17.0] – 2026-11-12

**Upgrading:** follow "Upgrading from 2.16.3" in [INSTALL.md](INSTALL.md) (from 2.14 or 2.15, its "From 2.14 or 2.15"). In short:
- **Database:** update it with `database/openvdm_216_to_217.sql`. From 2.16.0, run `database/openvdm_2160_to_2161.sql` first.
- **Trackline hooks:** in your `openvdm.yaml`, remove `-u` from the `build_cruise_tracks.py` and `build_lowering_tracks.py` hooks, and change any 2.16.0 option names that 2.16.1 and 2.16.2 warned about: `--no_combine`, `--kml_only`, `--geojson_only`, `--config_file` and `--gps-sources` (#388, #392).
- **Trackline scripts:** copy the updated `build_cruise_tracks.py.dist` and `build_lowering_tracks.py.dist` over your copies, keeping your own position sources (#366, #399, #600, #639).
- **Database backups:** if you use `bin/db_backup_restore.py`, copy the updated `db_backup_restore.py.dist` over your copy, and make the backups you already have readable only by their owner, e.g. `chmod 700 /opt/openvdm/database/backups` and `chmod 600 /opt/openvdm/database/backups/*.sql`. They hold the transfers' passwords (#603).
- **Overlay layers:** if you use `bin/build_overlay_layers.py`, copy the updated `build_overlay_layers.py.dist` over your copy, keeping your own GeoTIFF sources (#602).
- **Parsers and plugins:** copy the updated `.dist` files of the parsers and plugins you use over your copies (`git pull` doesn't update them): the NMEA and instrument parsers that read timestamped log files (#554, #555–#560, #563–#569), the CTD profile parser (#571), the GeoTIFF parser (#573), and the OpenRVDAS, ROV OpenRVDAS and EM302 plugins (#574). A parser copy that isn't updated still works, but doesn't count lines without a timestamp as bad rows.
- **Worker API key:** if `workerApiKey` in `openvdm.yaml` and `WORKER_API_KEY` in `www/app/Core/Config.php` are still `change-me-to-a-strong-random-value`, re-run the installer, which replaces it, or set both to the same random value (e.g. from `openssl rand -hex 32`) and restart the workers. The API refuses the placeholder, so transfers fail until it's set (#605).
- **Vessel and vehicle settings:** re-run the installer, which asks for them, or copy the `vessel` and `vehicle` blocks from `openvdm.yaml.dist` into your `openvdm.yaml` (#365, #674).
- **Python packages:** 2.17 needs Jinja2 for the cruise README. Re-running the installer installs it, or run `pip install -r requirements.txt` in OpenVDM's venv as the OpenVDM user. Then restart the workers (#431).
- **README templates:** re-running the installer copies them. Or, as the OpenVDM user, copy `server/etc/cruise_readme.md.j2.dist` to `server/etc/cruise_readme.md.j2` and `server/etc/lowering_readme.md.j2.dist` to `server/etc/lowering_readme.md.j2`. Without them, the READMEs aren't written: Export OpenVDM Config, Export Lowering Config and the Rebuild README tasks fail, and Setup New Cruise/Lowering and Finalize post an OpenVDM message (#431, #445, #501).
- **README settings:** copy the `cruiseReadme` and `loweringReadme` blocks from `openvdm.yaml.dist` into your `openvdm.yaml`; the installer doesn't add them. Without them, the READMEs are written as `README.md` rather than named after the cruise and lowering (#431, #445, #638).
- **PHP packages:** 2.17 needs PHP's `mbstring` extension and the `league/commonmark` Composer package, which format the descriptions on the File Naming Guide. Re-running the installer installs both. Or install `php8.x-mbstring` (Debian/Ubuntu, your PHP version) or `php-mbstring` (RHEL) and restart Apache (and `php-fpm` on RHEL 10). After updating the code, run `composer install --no-dev` in `www/` as the OpenVDM user: `www/composer.lock` comes with the code from 2.17, and git replaces the one an earlier install wrote. Without the package or the extension, the File Naming Guide shows descriptions as plain text and says what's missing (#460, #643).
- **Supervisor:** re-running the installer starts the workers through `server/lib/worker_launcher.py`, which posts an OpenVDM message when a worker fails. Without it, the workers start as before, but their failures are only in their logs (#503).
- **Ubuntu 26.04:** re-running the installer turns off PHP's PCRE JIT for Apache. Or add `pcre.jit=0` to `/etc/php/8.5/apache2/conf.d/99-openvdm.ini` and restart Apache (#662).

### Added
- **Cruise Description:** an optional, multi-line description on the Setup New Cruise and Edit Cruise forms. It's returned by `getCruiseConfig` (and `api/warehouse/getCruiseDescription`), saved in each cruise's config file (`cruise_config.json`), and shown on the main page's cruise information panel. Cruises from before 2.17 have an empty description. The CoreVars `value` column becomes `text`, since `tinytext` holds only 255 bytes (#367).
- **Vessel settings in `openvdm.yaml`:** a `vessel` block with the vessel's name, its operator (the organization that operates it) and the operator's contact email (#693), and, only for vessels that submit data to R2R, an `r2r` sub-block with R2R's vessel, operator and scheduler IDs.
  - The installer asks for them. It asks for the R2R IDs only if the vessel submits data to R2R (default no), and on a re-run it keeps the values in `openvdm.yaml`.
  - **R2R vessels:** the installer asks the R2R question first. On yes, it fetches R2R's vessel list (`https://service.rvdata.us/api/vessel/`) and lists the active vessels (or all of them) to pick from. The picked vessel's record gives the defaults for the vessel name, operator, R2R vessel ID (ICES code) and operator ID, and `org.unols` as the scheduler ID for UNOLS vessels; each can still be changed. A vessel that isn't listed, or R2R being unreachable, falls back to typing the details in. On a re-run, the vessel in `openvdm.yaml` is the default choice (#462).
  - Each cruise's config file (`cruise_config.json`) gets the block as `vessel`, and `OpenVDM.get_vessel_config()` returns it for plugins and hooks (#365).
- **Names for cruises and lowerings:** some organizations call cruises expeditions or voyages, and lowerings dives or deployments. The installer now asks what a cruise is called and its plural (default `Cruise` and the name + "s"), and, for an install used with a vehicle, the same for a lowering. It sets `CRUISE_NAME` and `LOWERING_NAME` in `Config.php`, which most of the web pages' labels already used but the installer always reset to Cruise and Lowering, and the new `CRUISE_NAME_PLURAL` and `LOWERING_NAME_PLURAL`. A re-run keeps the names in `Config.php`.
  - **Data directory, Samba share and web address:** on a new install they're named after the cruise name, e.g. `Voyage` gives `<data root>/VoyageData`, the `VoyageData` share and `http://<host>/VoyageData/`. An existing install keeps its `CruiseData` directory, share and address whatever the name, so its data and links don't move.
  - **Web pages:** the help text and the File Naming Guide use the names in place of "cruise" and "lowering", in lower case in a sentence except for words in capitals such as "ROV" (`Helpers\Terms`).
  - **READMEs:** the cruise and lowering README templates name them as the install does (`terms` in their variables), from the new `api/warehouse/getTerms` (`OpenVDM.get_terms()`).
  - OpenVDM's own messages still say cruise and lowering (#684).
- **Vehicle settings in `openvdm.yaml`:** a `vehicle` block with the name, operator (the organization that operates it) and the operator's contact email of the vehicle (ROV, HOV, AUV) whose dives are the lowerings.
  - The installer asks whether OpenVDM will be used with a vehicle (default no) and, on yes, for its name, operator and contact email. The operator and email default to the vessel's. On a re-run it keeps the values in `openvdm.yaml`. On a new install, yes also turns on lowering components. The sample data follows the answer: with no vehicle (the default) it's installed cruise-only, with its lowering-level transfers disabled, no sample lowering and no Lowering tab (#681).
  - Each lowering's config file (`lowering_config.json`) gets the block as `vehicle`, left out without a vehicle, and the lowering README names the vehicle, its operator and email, read from that file. `OpenVDM.get_vehicle_config()` returns it for plugins and hooks (#674).
- **Descriptions for collection systems and extra directories:** an optional, multi-line Description on the add and edit forms of collection system transfers and extra directories, required ones included, says what a directory holds. It's shown as a tooltip on the long name in their lists, returned by the API and `getCruiseConfig`/`getLoweringConfig`, and saved with each entry in the cruise and lowering config files. The required `Dashboard_Data` and `From_PublicData` directories come with a description; the database update adds it unless you've written your own. Existing entries have no description until you add one (#432).
- **File Naming Guide:** a new page, linked from the Collection System Transfers page and, for logged-in users, the **Links** menu (the database update adds the link, #458), tells the technicians who set up the acquisition systems what each collection system's files must be called to be copied, from its Include, Exclude and Ignore filters as they are now. It's laid out to print (or save as PDF) to post by a workstation.
  - **For each enabled collection system** (disabled ones optionally, or one at a time): its description (with any Markdown in it formatted, as in the READMEs, #460), where its files are collected from (no credentials), and its patterns in words with the cruise and lowering IDs filled in, e.g. `*{cruiseID}*.raw` is "anything, then `RR2601`, then anything, then `.raw`", with an example name where the pattern pins one down.
  - **What happens to each file:** copied (matches an Include pattern), not copied and listed under Filename Errors (matches an Exclude pattern, or no Include pattern), or skipped without being reported (Ignore). Plus the other rules that apply: case-sensitive names, ASCII-only names, the cruise or lowering dates (Use start date), files still being written, empty files and the default-ignored system files.
  - **Patterns that can never match** for their transfer type are flagged, e.g. an SMB or FTP pattern that doesn't start with `*`, since those files are checked by a path under a temporary mount point.
  - A key explains the placeholders (`{cruiseID}`, `{loweringID}`, `{YYYY}`, `{YY}`, `{mm}`, `{DD}`, `{HH}`, `{MM}`, `{SS}`) (#451).
- **Description templates:** so that descriptions are written the same way and read as part of the READMEs, a new collection system transfer's or extra directory's Description starts from a template in a standard Markdown structure: a paragraph about the source (the instrument or acquisition system, and what it records) or, for an extra directory, what's put there; a **Files:** list with one item per file type, e.g. `` `*.all`: raw multibeam data, one file per survey line ``; and an optional **Sub-directories:** list. The add forms start with the template; on the edit forms, a **Use template** button fills an empty Description with it. When the form is saved, a line still showing its `<...>` prompt is left out, and so is a section label with nothing left under it, so an untouched template saves no description and an unfilled **Sub-directories:** section disappears. Headings in a description are saved as bold text, since the READMEs put it under the folder's own heading. The templates are `CST_DESCRIPTION_TEMPLATE` and `EXTRA_DIRECTORY_DESCRIPTION_TEMPLATE` in `Config.php` (set one to `''` to turn it off); without them, as in a `Config.php` from before 2.17, the defaults are used. The required `Dashboard_Data` and `From_PublicData` directories' descriptions follow the structure (#449, #499).
- **Cruise README:** OpenVDM writes a README (`RR2601_README.md` for cruise RR2601) at the top of the cruise directory describing the cruise and its layout, for whoever opens the cruise data later. It's rebuilt whenever the cruise config is exported: Setup New Cruise, Edit Cruise, Finalize (before the cruise data transfers) and Export OpenVDM Config.
  - **Contents:** the cruise details (name, description, vessel, chief scientist, dates, ports, location, extent, finalized date, vessel operator); each enabled collection system's and extra directory's folder with its long name and description (#432); each lowering's layout, when lowerings are used; and OpenVDM's own files (cruise config, MD5 summary, data dashboard manifest).
  - **Template:** a Jinja2 template, `server/etc/cruise_readme.md.j2`, which the installer copies from its `.dist` when it doesn't exist yet; edit it to change the README. Without the copy, the README isn't written and the failure says to make it; the `.dist` is never used in its place (#501). The new `cruiseReadme` block in `openvdm.yaml` turns the README off, renames it or points to another template. Without the block, the README is written as `README.md` from the default template.
  - **An existing README is kept:** OpenVDM marks the first line of the file it writes, and won't replace a file of that name it didn't write, e.g. one a collection system copied to the top of the cruise directory. It reports that instead.
  - **Rebuild it any time:** the new **Rebuild the Cruise README** maintenance task on the Configuration page rebuilds it from the template, e.g. after you edit the template or a directory's description. It too leaves a README that OpenVDM didn't write alone. The database update adds the task.
  - **Failures:** a README that can't be written fails Export OpenVDM Config and Rebuild the Cruise README. Setup New Cruise and Finalize carry on and post an OpenVDM message.
  - The README is added to the MD5 summary and belongs to the warehouse user (#431).
- **Cruise extent:** `bin/build_cruise_tracks.py` sets the current cruise's bounding box (`cruiseExtent`) from one position source's whole track on every run.
  - **Source:** the position source marked `extent: true`, else the first.
  - **Antimeridian:** a track that crosses it gives westernmost > easternmost, as R2R does.
  - **Where it's available:** `getCruiseConfig` (and `api/warehouse/getCruiseExtent`) and each cruise's config file (`cruise_config.json`).
  - **New cruises and switching:** Setup New Cruise clears it, and switching cruises in Edit Cruise loads that cruise's extent.
  - **Setting it:** only workers can, through `api/warehouse/setCruiseExtent` with the worker key. `--no-set-extent` skips it. If nav-qa-processing's OpenVDM hook sets the extent from its quality-checked fixes, add `--no-set-extent` to the `build_cruise_tracks.py` hook.
  - **Failures:** if setting the extent fails, the script reports it and exits 1, as it does for a failed MD5 update, so the hook's OpenVDM message says why (#366, #388).
- **Lowering README:** each lowering's directory gets a README too (`RR2601_J2-1601_README.md`), for when a dive's folder is handed on by itself (#445).
  - **Contents:** the lowering's ID, dates, extent and finalized date; the cruise it belongs to and the vessel; each enabled lowering-level collection system's and extra directory's folder with its long name and description; and its config file, with where the cruise's MD5 summary and the lowering's data dashboard manifest are.
  - **When it's built:** after each lowering config export (Setup New Lowering, Finalize Lowering, Export Lowering Config), and by the new **Rebuild the Lowering README** maintenance task (shown when lowerings are used). Unlike the cruise README, a failure fails these tasks, since the README is their last step.
  - **Template and settings:** `server/etc/lowering_readme.md.j2`, which the installer copies from its `.dist` when it doesn't exist (required, like the cruise one), and a `loweringReadme` block in `openvdm.yaml` like `cruiseReadme`.
- **README file names with the cruise or lowering ID:** the `filename` of `cruiseReadme` may use `{cruiseID}`, and that of `loweringReadme` `{cruiseID}` and `{loweringID}`, e.g. `"{cruiseID}_{loweringID}_README.md"` for `RR2601_J2-1601_README.md`, so a README is still identifiable once it's separated from its folder. Keep the quotes: a name starting with `{` is a YAML error without them. `{loweringID}` can't be used for the cruise README, which covers every lowering (#447). `openvdm.yaml.dist` names them `"{cruiseID}_README.md"` and `"{cruiseID}_{loweringID}_README.md"` (#638).
  - The same safeguards as the cruise README: no credentials reach the template, a README OpenVDM didn't write is never replaced, and the file belongs to the warehouse user and is added to the MD5 summary.
- **Lowering extent:** `bin/build_lowering_tracks.py` sets the current lowering's bounding box (`loweringExtent`) the way `build_cruise_tracks.py` sets the cruise's, for tools that need a dive's area.
  - **Source:** the position source marked `extent: true`, else the first. Across the antimeridian, westernmost > easternmost. `--no-set-extent` skips it, and with `-l` it's only set for OpenVDM's current lowering. If setting it fails, the script exits 1.
  - **Where it's available:** `getLoweringConfig` (and `api/warehouse/getLoweringExtent`), and so each lowering's config file (`lowering_config.json`), which is where earlier lowerings' extents are kept. Only workers can set it, through `api/warehouse/setLoweringExtent` with the worker key.
  - **Setup and switching:** Setup New Lowering and Setup New Cruise clear it. Switching to another lowering (in Edit Lowering, or the latest lowering Edit Cruise selects) loads that lowering's extent from its lowering config file (`lowering_config.json`).
  - The code that picks the source and computes the extent is shared by both scripts in `server/lib/tracks.py` (#399).
- **`openvdm.yaml.dist` trackline hook examples:** commented-out `postDataDashboard` blocks for `build_cruise_tracks.py` and `build_lowering_tracks.py`. Each uses the `{collectionSystemTransferName}` token for the collection system, and shows `--position-sources`, `--extra-directory` and `--no-set-extent` commented out (#396).
- **Position sources files for the trackline hooks:** `server/etc/cruise_position_sources.yaml.dist` and `lowering_position_sources.yaml.dist`, for the hooks' `--position-sources` option, so a ship's position sources can be kept out of the scripts. The installer copies each one when its copy doesn't exist yet; edit the copies. They list the sample data's sources (`OpenRVDAS`'s POSMV GGA, and `ROV_OpenRVDAS`'s two USBLs and SPRINT) and say what each field means (#639).
- **`openvdm.yaml.dist` navigation QA hook examples:** commented-out blocks for [nav-qa-processing](https://github.com/OceanDataTools/nav-qa-processing)'s OpenVDM hook, as its INSTALL.md gives them: in `postCollectionSystemTransfer`, after a transfer of the GNSS feed's collection system (`OpenRVDAS` in the example) with new or updated files, at most every 6 hours; and in `preFinalizeCurrentCruise`, for the cruise's final reports. The finalize command names the transfer, since `{collectionSystemTransferName}` has no value there. `preFinalizeCurrentCruise` takes one `commandList`, so its Sealog export and navigation QA examples share it. Copy the blocks you want into your `openvdm.yaml` (#653).
- **`openvdm.yaml.dist` CTD QA hook example:** a commented-out command for [sbe-qa-processing](https://github.com/OceanDataTools/sbe-qa-processing)'s OpenVDM hook, as its INSTALL.md gives it: in `postCollectionSystemTransfer`, after a transfer of the `CTD` collection system with new or updated CTD files, it writes the CTD QA reports to the `CTD_QA` extra directory. Only a transfer's first entry is used, so it shares the `CTD` entry with the `plot_ctd_casts.py` example (#697).
- **Warning about workers that aren't running:** when a worker can't start (e.g. a missing Python package, or a missing `openvdm.yaml`), the web pages carried on as if its tasks could run: they waited or failed, and the reason was only in Supervisor's log. The Configuration page now asks the Gearman job server which OpenVDM workers are registered and lists those that aren't, with their tasks, and says so if the job server can't be reached. The warning updates every 15 seconds. `api/gearman/getWorkerStatus` returns the same information (#503).
- **Failed workers post an OpenVDM message:** the installer starts each worker through `server/lib/worker_launcher.py`. When a worker raises an exception, including while it's loaded (as with a missing package), the message names the worker, the error and, for a missing package, how to install it. The same failure is posted at most once an hour per worker, since Supervisor restarts a failed worker several times. A worker that can't read `openvdm.yaml` can't post, since the site's address is in it; the Configuration page's warning covers that (#503).
- **Clearer `openvdm.yaml` errors:** a missing file's error names it and says to copy `openvdm.yaml.dist`; an empty file, or one that isn't a mapping of settings, fails as it's read instead of with a `TypeError` later; and a YAML error is logged with the file's path (#503).
- **Why the System Status card is yellow:** the card at the top of each page turns yellow when the system is on but the current time is before the cruise's start date or after its end date, with nothing saying why. It now shows a question mark whose popup gives the current time and the date it's past, says that transfers set to skip files outside the cruise start/stop times won't transfer files written now, and points to Edit Current Cruise (#637).

### Changed
- **INSTALL.md states the memory OpenVDM needs:** at least 4 GB. 2 GB isn't enough: on a 2 GB test install, the kernel ran out of memory and repeatedly killed MySQL and the workers (#657).
- **Show Lowering Components is on the System tab:** the switch that turns lowerings on for the whole install moved from "Other Options" on the Setup New Cruise and Edit Cruise forms to **System Behaviors** on the Configuration page's **System** tab. Turning it on still rebuilds the current cruise's directory, so the cruise gets its lowering base directory (#676). Setup New Cruise also loses its **Ship-to-Shore Transfers** switch, and with it the "Other Options" table: ship-to-shore transfers are turned on and off on the Ship-to-Shore Transfers page (#691).
- **Setup New Cruise deletes all OpenVDM messages,** so the Messages page and the navbar's new-message count only show messages about the current cruise. They're deleted once the form passes its checks, before the new cruise is set up, so a message the setup posts (e.g. that it failed) is kept. A rejected form deletes nothing, and Edit Cruise, Finalize and switching cruises don't delete messages (#403).
- **Directory fields are cleaned up on the server too,** with the same rules as the forms, so a collection system transfer's Source and Destination Directories, a cruise data transfer's Destination Directory and the shoreside data warehouse's Destination Directory are saved the same way whether or not the form's scripts ran. Runs of slashes now collapse in these fields, e.g. `/data//xbt/` becomes `/data/xbt`. The forms share one script for this (#630).
- **`www/composer.lock` is tracked:** it was ignored, so each install resolved its own, and an update kept the old one, which left out PHP packages added since: with 2.17's `league/commonmark`, the File Naming Guide failed to load. The lock now comes with the code, pinned to PHP 8.2 (the oldest `composer.json` allows), so every install gets the same package versions. Updating the code replaces the lock an earlier install wrote, and CI checks the lock matches `composer.json` and runs the PHP tests on PHP 8.2 to 8.5 (#643).
- **The MD5 checksum file size limit is off by default,** so a new install checksums every file in the MD5 summary. It was on, at 10 MB, so many ordinary data files (multibeam, imagery, video) got `*` in place of a checksum. Turning it on from the System page now starts it at 100 MB. Existing installs keep their settings (#667).
- **A new install's cruise starts on the install day:** the default cruise had fixed dates in 2026, so a new install's System Status card turned yellow once they had passed (#637). The installer now starts it on the install day (UTC), ending 30 days later, with the year in its ID (`ODT2701` in 2027; `ODT2601` with the sample data, whose files are named after it), and starts the default lowering on the same day. Re-running the installer over an existing database leaves them alone. The default ship-to-shore transfers are numbered 1–3 (#647).
- **Dependencies:** moment 2.31.0, for its path traversal advisory (GHSA-4p3w-j4w9-5jqw), and league/commonmark 2.10.7. Bootstrap 3's `npm audit` finding remains (#178) (#672).
- **Docs and comments name the config files by their defaults:** the cruise config file is `cruise_config.json` (`CRUISE_CONFIG_FN`), not `ovdmConfig.json`, a name OpenVDM stopped using in 2022, and the lowering config file is `lowering_config.json`. `Config.php.dist`'s file name comments no longer say to update the ship-to-shore transfers after changing a name, since their placeholders follow it (#679). Four routes for editing file names, which had no page behind them, are removed (#683).
- **Development:** unit tests (#505), with shared fixtures, for the server libraries, the API wrapper, the workers, the parsers and plugins, and the `bin/` and `utils/` scripts (#506–#514). They run in GitHub Actions on every pull request, on Python 3.11 and 3.13, with ruff and the pre-commit hooks. `requirements-dev.txt` installs pytest and pytest-cov, and coverage can't drop below `.coveragerc`'s floor (97%). PHPUnit tests of the web app's helpers run on PHP 8.2 to 8.5 (#515), and `npm test` runs the form helpers' tests in jsdom (#516). The Actions use their Node.js 24 versions (#518). pytest no longer reports the Test Setup workers' functions as errors, and unused imports are removed from the parser templates. No effect on running installs.

### Removed
- **Trackline scripts' 2.16.0 options:** `build_cruise_tracks.py` and `build_lowering_tracks.py` no longer accept the names that 2.16.1 deprecated:
  - `--no_combine`, `--kml_only` and `--geojson_only`; use `--no-combine`, `--kml-only` and `--geojson-only`;
  - `--config_file` and `--gps-sources`; use `--position-sources`.
  - `-u/--username` is removed too: `-o` output keeps whoever wrote it, and extra directory output belongs to the warehouse user, as before.
  - A hook that still uses one stops with a usage error (#388, #392).

### Fixed
- **Transfer passwords in the workers' debug logs:** when a worker runs with debug logging (`-v`, e.g. while troubleshooting; Supervisor starts them without it), it logged each job's payload as it was. A Test Setup job's payload carries the add or edit form's fields, including any password typed into it. The SSH cruise data transfer also logged its rclone remote's `pass`, which `rclone reveal` turns back into the password. Payloads are now logged with every non-empty `rsyncPass`, `smbPass`, `sshPass` and `ftpPass` shown as `****` (`transfer_utils.redact_payload()`), a payload that isn't valid JSON isn't logged, and the rclone remote's `pass` is shown as `****` (#430).
- **Test Setup's message for an SMB share that won't mount:** for a collection system transfer it said *Could not connect to SMB server*, although the server check had passed; it now says *Could not connect to SMB share*, as the cruise data transfer check does. The log message when checking for a macOS SSH server fails no longer says "Dawin" (#520, #521).
- **Cruise data transfers without rclone or an rsync password fail instead of crashing:** a missing rclone, or an rsync destination whose password the web app didn't send (worker API token), crashed the job (*Worker crashed: …*). The transfer now fails with *rclone is not installed* or *rsyncPass not available* (#524).
- **Ship-to-shore worker stopped before its first job:** it crashed (`AttributeError`) when Supervisor stopped or restarted it before it had run a job, e.g. on a reboot or upgrade. It now shuts down cleanly, and shutting it down also stops a copy in progress (#526).
- **Test Setup crashes:** Test Setup showed *Worker crashed: AttributeError …* instead of the reason for a transfer the web app couldn't find (e.g. deleted while its form was open), for a malformed job, and, for cruise data transfers, when the cruise directory doesn't exist. Each is now reported as a failed test with its reason, and a malformed job no longer sets an error on the previous transfer tested (#528, #529).
- **Setup New Cruise with a PublicData file it can't delete:** a file it couldn't delete in a PublicData subfolder crashed the job (`KeyError`) instead of failing *Clear out PublicData directory* with the reason (#539).
- **JSON files that can't be written fail their step instead of crashing the worker:** when a transfer log, dashboard file or config couldn't be opened (e.g. a folder the worker can't write to), the worker crashed; the step now fails with *Unable to create data file* (#541).
- **A `logfilePurgeTimedelta` the scheduler can't read no longer stops it:** a value without a unit (`"12"`), with weeks (`"1 week"`, which `openvdm.yaml.dist` said was allowed) or otherwise unreadable stopped the scheduler on every cycle, so no transfers ran. Weeks and decimals (`"1.5 days"`) now work; an unreadable value, or a missing log directory, is logged and purges nothing, and a problem purging logs no longer stops the scheduling of transfers (#540).
- **`--no-combine` trackline files:** `build_cruise_tracks.py` and `build_lowering_tracks.py` with `--no-combine` wrote no tracklines: they read only the old dashboard file format, while the data dashboard writes one entry per data type (as the OpenRVDAS plugin returns it), so every file was logged as invalid. They now read the position source's data type from either format (#536).
- **Setup New Cruise and Setup/Finalize New Lowering without hook tasks:** with no `hooks` for the task in `openvdm.yaml`, the job ran itself again instead of completing, over and over until Python's recursion limit, and its task status was never set. It now completes. The default `openvdm.yaml.dist` lists hook tasks for all three, so only sites that removed them were affected (#547).
- **A job whose payload can't be read fails its task:** the cruise, lowering, directory, data dashboard, MD5 summary and post-hook workers crashed on it, or set the error on the previous job's task. The data dashboard worker also counted the job as passed and ran its hook tasks (#544).
- **Set CruiseData Directory Permissions** fails when the cruise directory's ownership or permissions can't be set; it reported success (#545).
- **A cruise or lowering config file that isn't valid JSON** (e.g. cut short by a full disk) fails Export Config with the reason, keeping the file and its finalized date, instead of crashing the worker (#548).
- **Hook tasks after a failed setup**: Setup New Cruise, Setup New Lowering and Finalize Current Lowering skip their hook tasks for a job that fails before it has a cruise or lowering ID (a payload that can't be parsed, or no current lowering). The hooks used to get the previous job's cruise or lowering (#552).
- **Post-hook commands with a missing placeholder value**: a command that uses `{cruiseID}`, `{loweringID}`, `{collectionSystemTransferID}` or `{collectionSystemTransferName}` when it has no value (e.g. no current lowering) isn't run, and the hook reports it. It used to run with the placeholder left in as text. A job without files no longer leaves `{newFiles}`/`{updatedFiles}` in the command either (#586).
- **Lowering tracklines:** `build_lowering_tracks.py` rejected every collection system as "not related to a lowering". It compared `cruiseOrLowering` with the string `"1"`, but the API returns a number, so no lowering trackline or lowering extent was ever written (#600).
- **World-readable database backups:** `db_backup_restore.py` wrote each backup with the umask's permissions, usually readable by every user, although it holds the whole database, including the transfers' passwords. Backups are now readable only by their owner (0600), in a folder only the owner can open when the script creates it (0700), and an existing backup is never overwritten (#603).
- **No GeoTIFF overlays on the map:** `build_overlay_layers.py` only read the old data dashboard file format, with `visualizerData` at the top level. The data dashboard writes each file keyed by data type now, so every GeoTIFF file was skipped as invalid and `overlay_layers.json` was empty. It reads both formats, with the trackline scripts' code (`geojson_utils.visualizer_entries()`), and makes a layer of each GeoTIFF entry in a file (#602).
- **Stop for a transfer that had just finished:** its PID was already 0, as every idle transfer's and task's is, so Stop matched the first idle transfer in the list: it set that one idle (clearing its error status) and posted "Manual Stop of transfer" with its name. Stop now changes nothing when there's no PID, and says no job is running (#590).
- **The placeholder worker API key was accepted:** a site that kept `change-me-to-a-strong-random-value` as its worker key, which anyone can read in the source, gave every transfer's passwords to any request that sent it. The API now refuses the placeholder, and the workers don't send it: they log a warning saying to set a real key (#605).
- **API errors ignored when setting a status:** the `OpenVDM` methods that set a transfer's or task's status, post a message, track a Gearman job, set the cruise or lowering size, or clear an error only noticed when the API couldn't be reached. An error response, such as a 404 for a missing route or a 500 from a PHP error, was ignored, and the worker carried on as if it had worked. They now raise on an error response, as the cruise and lowering extent setters already did (#594).
- **`OpenVDM.clear_error_task()` never cleared an error:** it compared the task's status with the string `'3'`, but the API sends it as the number 3, so a task in error was never set idle. Nothing in OpenVDM calls it, but a site's own scripts may (#593).
- **`OpenVDM.get_required_extra_directory()` and `get_ship_to_shore_transfer()` always failed:** they called API endpoints that don't exist, so they got an error page instead of the record. They now find it by ID in the lists of required extra directories, and of optional and required ship-to-shore transfers. Nothing in OpenVDM calls them, but a site's own scripts may (#592).
- **Data dashboard crash on a plugin that returns nothing:** a plugin returning `None` for a file, e.g. one without data, crashed Update or Rebuild Data Dashboard, and the job's other files weren't processed. The file is now skipped with "No output from plugin", like an empty result (#581).
- **Data dashboard update replaced a manifest it couldn't read:** a manifest cut short, e.g. by a full disk, was taken to be empty, and the update wrote a new one listing only its own files, so every other file dropped off the dashboard until a rebuild. The update now fails, leaves the manifest as it is, and says to run Rebuild Data Dashboard (#582).
- **Stale data types on the data dashboard:** when an update reprocessed a file that no longer had one of its data types (e.g. `gga` and `hdt`, now only `gga`), the manifest kept the entry for the type it lost, pointing at a dashboard file without that data. Those entries are now dropped (#583).
- **Rebuild Data Dashboard's progress past 100%:** each transfer's share of the progress was shifted by one, so a rebuild of one transfer showed 90% to 170%, and of three, up to 116%. The transfers now share 10–90% in order (#584).
- **Stopped Update MD5 Summary reported success:** if Stop arrived while files were being hashed, the hashes done so far were saved and the job passed, leaving the other files with old hashes or none, and nothing to say so. A stopped update now fails "Calculate Hashes" with "Job was stopped by user" and leaves the summary as it was, as a stopped rebuild does. Run Rebuild MD5 Summary to add the files it didn't (#579).
- **Stop reported success when it couldn't signal the job:** if the job's process couldn't be signalled, e.g. it was run by another user, Stop added a failed part but then a passed one, set the transfer or task idle and posted "Manual Stop of ...", while the process was still running. Stop now fails and leaves the transfer or task as it is (#589).
- **Size cacher crashes:** without a current cruise (e.g. a new install), or when the API failed while it stored the sizes, the size cacher crashed and Supervisor kept restarting it, with the worker launcher's crash message each time. Without a cruise it now stores no sizes, and an API error is logged; both wait for the next pass (#588).
- **GeoTIFF parser ignored GDAL's errors:** it never checked its GDAL commands. A file gdalwarp couldn't read failed with an unclear `AttributeError` and left its temporary folder behind, and a GeoTIFF gdal2tiles.py couldn't tile pointed the dashboard at tiles that weren't there. Each command is now checked, and the file fails with GDAL's message; the temporary folder is always removed. Only 8-bit (Byte) GeoTIFFs can be tiled: others, e.g. a Float32 depth grid, now fail with gdal2tiles.py's message (#573, thanks to @Vamsi-2581).
- **Empty data sets on the data dashboard:** the OpenRVDAS, ROV OpenRVDAS and EM302 plugins kept a parser's output even when it found no data, so an empty or garbled file was listed on the dashboard with nothing in it. Their output is now kept only if the parser found something, as the CTD and XBT plugins do (#574, thanks to @Vamsi-2581).
- **Lines without a timestamp weren't bad rows:** `read_lines_with_timestamps()` skipped them without telling the parser, so a log with lines cut before their timestamp, or none at all, looked clean. They're now in each parser's Row Validity stat, Rows quality test and parsing-error message. `read_lines_with_timestamps()` takes an `errors` list for them (#554, #534).
- **GGA parser dropped each file's first position:** it skipped the first line by default, though OpenRVDAS logs have no header. Like the other NMEA parsers, it now reads it; `skip_header` still skips it (#555).
- **MWD parser's second speed in mph:** MWD's second speed is in m/s (unit `M`), but the parser charted it, and gave its stats and quality test, in mph, with a limit about 2.2 times too high. It's now `Speed m/s` (#556).
- **MWV and PSXN23 parsers and sentences without a checksum:** with `require_checksum` set to `False`, they still counted every sentence without a checksum as a bad row. They now read them, as the other NMEA parsers do (#557).
- **PSXN24, PASHR and HPR parsers read other sentences:** they took every line in the file as their own, so PSXN24 read a Seapath log's `$PSXN,23` attitude as rates, and PASHR counted other sentences as bad rows. They now read only `$PSXN,24` and `PASHR` sentences. The HPR parser couldn't read Hemisphere's heading, pitch and roll sentence at all: its fields left out `$PSAT,HPR`'s sentence type and time, so every line was a bad row. It now reads `$PSAT,HPR,time,heading,pitch,roll,type` sentences only, as Hemisphere's GNSS Technical Reference defines them, with a GPS (`N`) or gyro (`G`) heading (#558).
- **PSXN24 parser's heave velocity chart in m:** it's now in m/s, as its stat is (#559).
- **Direction charts showed 360 for north:** a 1-minute mean direction just under 360° was rounded to 360.0, while the other points near north were 0.x. `round_data()` now takes the angle columns and wraps them to 0, and the 13 parsers that average directions pass them (#560).
- **Met parser didn't check the checksum:** a corrupt or spliced `$WIM01` sentence whose fields still parsed was read as data. A sentence whose checksum doesn't match is now a bad row, as for the NMEA parsers; `require_checksum` (`--allow-missing-checksum`) reads sentences without one (#563).
- **Met parser failed DeltaT on 10-second data:** its limit was the MET's 10 s logging interval, so a few milliseconds of logger jitter put a third of the intervals over it, and the test failed on the sample data. The limit is now 15 s by default, and the new `max_delta_t` option (`--max-delta-t`) changes it (#564).
- **Sprint parser and a line cut short after the latitude:** the whole file got no output (geopy's "Point coordinates must be finite"). Such a line is now a bad row (#565).
- **Paro parser counted lines without a depth as good rows:** lines such as `$DPT,,0`, which the sample's ROV logs have by the thousand while the sensor is off, counted in Row Validity and the Rows test. They're now left out, as the CTD, O2 and compensator pressure parsers leave theirs out (#566).
- **Fluorometer parser's Chlorophyll Validity was reversed:** it was `[out of range, in range]`; it's now `[in range, out of range]`, like every Validity stat (#567).
- **PAR2 parser's irradiance units:** long- and short-wave irradiance were charted in `μE/cm2sec`, a PAR unit, and their stats had none. Both are now in W/m² (#568).
- **SSV parser reported SV Validity twice:** the first only checked the upper limit, so the two disagreed for a value below it. Only the one checking both limits is left. The SSV and SBE38 parsers no longer take the `sbe38` argument they didn't use; a site plugin passing it gets a `TypeError` (#569).
- **CTD profile parser counted a short scan as lost scans:** it read a scan's scan count before checking its length, so one line cut short looked like hundreds of lost scans and failed HEX Lost Scans. The count now comes only from whole scans; the short line is still a bad row (#571).
- **Writing a parser: `RecursionError` instead of a clear error:** a parser that implemented neither `parse()` nor `process_file()`, or whose `parse()` called `super().parse()`, made the base class's `parse()` and `process_file()` call each other until Python gave up. It now raises "<Parser> must implement parse() or process_file()" (#533).
- **Trackline scripts: unclear errors for some position sources:** a source given as a bare name (e.g. `PositionSources: [gps]`) failed with an `AttributeError`, and an empty list with an `IndexError` when the extent source was chosen. Both now say what's wrong, like the other mistakes in the position sources YAML (#537).
- **A directory of `//` saved as none:** the collection system transfer form's Source Directory and the shoreside data warehouse form's Destination Directory turned `//` into an empty value, so a root typed with a doubled slash was saved as no directory at all. They now keep it as `/`, as the cruise data transfer form does since #247 (#608).
- **A collection system transfer's Destination Directory of `/`:** `/` stands for the cruise (or lowering) directory itself, and the controller and the transfer take it that way, but the form turned `/` and `//` into an empty value, which it then refused. The form now keeps it as `/`. Rebuild Data Dashboard joined a `/` to the cruise directory as an absolute path, so it would have listed the whole filesystem. It now reads it as the cruise (or each lowering's) directory, as the transfer does (#629).
- **Placeholders in a Destination Directory on rebuild and ship-to-shore:** Rebuild Data Dashboard used a collection system transfer's Destination Directory as written, so one with `{cruiseID}` (e.g. `{cruiseID}_SCS`) was looked for under that literal name, and its files were left out of the rebuilt dashboard without an error. A cruise transfer whose Destination Directory has `{loweringID}` is now rebuilt from each lowering, as the transfer writes it. Ship-to-shore transfers had the same problem with `{cruiseID}` and `{loweringDataBaseDir}` in their source's Destination Directory, and found no files for a source whose Destination Directory is `/`. The Dashboard_Data directory's placeholders are filled in too (#635).
- **System Status card colour on refresh:** the card's refresh every 5 seconds only looked at whether the system was on and never removed the yellow, so a card yellow for the cruise's dates stayed yellow when the system was turned off or the dates were corrected, and a green card didn't turn yellow when the cruise's end date passed, until the page was reloaded. The refresh now gets the cruise dates check from `api/warehouse/getSystemStatus` (#637).
- **Lowering tracklines found no files with the default position sources:** `build_lowering_tracks.py`'s embedded sources used the data types `usbl_pri_gga`, `usbl_sec_gga` and `sprint`, but `rov_openrvdas_plugin.py` writes `rov-usbl-pri`, `rov-usbl-sec` and `rov-sprint`, so no lowering tracklines were built. They now use the plugin's types (#639).
- **Composer's unzip warning on Debian/Ubuntu:** the installer installed `unzip` only on RHEL/Alma, so on Debian/Ubuntu, `composer install` warned that it was unpacking the PHP packages (`league/commonmark` and its dependencies) without it, which can lose file permissions and report archives as corrupted. It now installs `unzip` there too (#645).
- **Sample data owned by the wrong user:** the sample data archive was made on a Mac, and the installer extracted it as root, which keeps the archive's owner, so the sample data directory, and the anonymous source and destination inside it, were owned by user 501 and group `staff`. The sample data directory was also left at mode 700, so the sample transfers couldn't get into it. The installer now gives all the extracted files to the OpenVDM user and makes the directory readable by others. **On an existing install:** run `sudo chown -R <openvdm user>:<openvdm user> /data/sample_data` and `sudo chmod 755 /data/sample_data` (or your sample data directory), then `sudo supervisorctl restart openvdm_sample_ftp` (#649).
- **Installer failures it carried on past:** the installer didn't check whether its package installs worked, so a failed `apt-get install` or `dnf install`, Composer's download, or `composer install` (run with `-q`, so its error wasn't shown) let it carry on, and the problem only showed when OpenVDM ran, e.g. a missing `mbstring` extension broke the File Naming Guide. It now stops with a message when any of these fail, and shows Composer's output. It also stops after downloading the code when the copy being run isn't the one in the branch it installs, since the packages come from the running copy: running an older copy (e.g. 2.16.3's for 2.17) installed the new code without the packages it needs. The message gives the command to run the right copy, with the same answers as defaults (#650).
- **A Windows path taken for an rclone remote:** the shoreside data warehouse form, and the cruise data transfer form for a Local Directory, took a Destination Directory such as `C:\data\ssdw` for the rclone remote `C:`, and the shoreside one disabled its SSH fields. A drive letter followed by a slash (or alone) is now a Windows path: the drive letter is dropped, as the collection system transfer form already did for its Source Directory (#630).
- **Database errors shown as a missing class:** when the web app couldn't connect to MySQL, every page failed with `Class "Helpers\Logger" not found`, and the database's error was lost. The page now shows the usual error message, and the database's error is logged in `www/errorlog.html` (#655).
- **Warnings about collection system transfer 0 and extra directory 0:** every cruise data transfer logged that it couldn't retrieve them, because `0` (no exclusion) in its exclude lists was looked up as an ID (#660).
- **Transfer workers ending on an API error:** when the OpenVDM API failed while a collection system, cruise data or ship-to-shore transfer, or a Test Setup, was starting, or while its status was being set, the worker exited and Supervisor restarted it, and the job got no result. Now the job fails, with the error as the transfer's status when the API can still set it, and the worker keeps running (#661).
- **Ubuntu 26.04: intermittent errors in the web interface and API:** Ubuntu 26.04's Apache service stops PHP's PCRE JIT compiler, and the warning that raises failed the first request each new Apache process handled. Pages showed "An error occured", and API calls returned that page instead of JSON, which could fail a transfer. The installer turns the JIT off for Apache's PHP when Apache's service blocks it (#662).
- **rclone transfers failing on files that are still being written:** a cruise data or ship-to-shore transfer using rclone failed ("rclone exited with code 6: ... can't copy - source file is being updated") when a file changed while rclone copied it, though everything else was copied. Now those files are skipped with a warning and copied on a later transfer, as rsync's vanished files already were. A `sync` transfer does its deletions on that later run (#668).
- **Collection system transfers not creating empty directories:** with "Skip empty directories" off, the source's empty directories weren't created in the cruise directory, because only files were listed for rsync. Now they're created, whatever their modification time, unless the transfer's ignore or exclude filters match them, and "Sync from source" no longer removes them from the destination (#659).
- **SSH collection system transfers with a staleness check hung:** for an SSH source that logs in with a password, with Staleness above 0, the staleness check listed the source again with the first listing's `sshpass` password file, which had already been deleted (#426). ssh then waited at its password prompt, the transfer stayed Running, Stop had no effect, and every later run hung the same way. The re-listing now gets a password file of its own. Since 2.16.2 (#688, thanks to @KaarelRaeis-SOI).
- **Apache kept an older PHP after an upgrade on Debian and Ubuntu:** the installer installed its PHP (8.3 where it's packaged) and Apache's module for it, but didn't enable the module, so a server upgraded from an older OpenVDM (e.g. 2.12, on PHP 7.3) kept the old one, and every page failed Composer's platform check (*Your Composer dependencies require a PHP version ">= 8.2.0"*). The installer now disables other PHP versions' Apache modules, enables its own, and stops if another stays enabled. It also points the `php` command at its PHP (`update-alternatives --set`, which leaves the alternative in manual mode), so Composer and the installer's own PHP commands use it (#699).
- **Ship-to-shore transfers sent no MD5 summary or cruise config:** since 2.11, the ship-to-shore worker filled in only `{cruiseID}` in include filters, so the required **MD5 Summary** (`{md5_summary_fn},{md5_summary_md5_fn}`) and **OpenVDM Configuration** (`{cruise_config_fn}`) transfers matched no files, and the shore side never got them. The file name placeholders are filled in again, and spaces around a filter's comma-separated patterns are ignored (#679).

---

## [2.16.3] – 2026-10-21

**Upgrading:** follow "Upgrading from 2.16.2" in [INSTALL.md](INSTALL.md). There's no database update, and the installer doesn't need to be re-run:
- add `killasgroup=true` to the transfer and Test Setup worker programs in the Supervisor config (#474);
- set `SITETITLE` in `Config.php` to v2.16.3 and restart the workers (`supervisorctl restart openvdm:*`), which the transfer fixes need;
- before setting OpenVDM back to On, run Test Setup on cruise data transfers to `/mnt`, `/media` or `/net`: one whose destination is on the root disk now fails (#464);
- optionally, copy the `rcloneConcurrency` block from `openvdm.yaml.dist` to change the rclone limits (#465).

### Changed
- **Fewer simultaneous rclone copies to local directories and SMB shares:** since 2.12, these cruise data transfers copy with rclone, whose defaults (4 files copying and 8 checks at once, for each job) made several jobs writing to the same disks or NAS contend for them, where rsync had copied one file at a time. They now copy 1 file and check 2 at once by default. The new `rcloneConcurrency` block in `openvdm.yaml` sets the limits: `local` for local directories (mounted or not) and SMB shares, and `remote` for rclone remotes (SSH and FTP destinations, `remote:path` destinations and ship-to-shore transfers), which keep rclone's defaults unless set. An `openvdm.yaml` without the block gets these defaults, and an invalid value is logged and its default used. See "Rclone concurrency" in [INSTALL.md](INSTALL.md#rclone-concurrency) (#465, #487, thanks to @KaarelRaeis-SOI).
- **Cruise data transfers to unmounted drives and shares fail instead of filling the root disk:** a Local Directory destination in `/mnt`, `/media` or `/net` must now be on a mounted filesystem even when **Destination Directory is mountpoint** is No. Test Setup, and the test that runs before each transfer, fail it if it's on the root filesystem, where an unmounted drive or share leaves an empty directory that the transfer would fill. The add and edit forms show a warning for such a destination left at No. A transfer that deliberately copies to a directory on the root disk inside these directories now fails; move its destination elsewhere (#464).

### Fixed
- **A transfer no longer runs as several copies at once:** whether a transfer was running was decided by its status, which Test Setup, Disable/Enable, Stop and `reboot_reset` could set back to Idle while its job was still running, and jobs picked up together could all claim it. Now a transfer job holds a lock file for the transfer (`/run/openvdm/cst-<id>.lock` or `cdt-<id>.lock`) while it runs, and a job that can't take it is ignored. The lock is released when the job ends or its worker is killed. The scheduler, Stop, Test Setup and `reboot_reset` check the lock, so they no longer start a second copy or reset a running transfer, and a status left at Running after a crash no longer blocks the transfer. Stop no longer signals a transfer's stored process ID when no job is running it. All transfer workers must run on the same host, as the installer sets them up (#478).
- **Transfer jobs no longer pile up in the queue while the workers are busy:** the scheduler queued another job for each transfer every interval, even when the last one was still waiting for a worker, and queued a ship-to-shore job every interval while the last run was still going. When workers freed up, the extra jobs were ignored or ran the transfer again straight away. The scheduler now gives each transfer's jobs a Gearman unique key, so gearmand merges a new one into the transfer's job that's still queued or running. A manual **Run** and a cruise or lowering finalize aren't merged, since they send their own settings (#479).
- **Ship-to-shore transfers are restarted after an hour again:** the scheduler is meant to stop a ship-to-shore run that has been going for an hour and start a new one, so a long run doesn't hold off files written since it started. It reset its timer on every pass, so at the default 5-minute interval the restart never happened. It now times each run from when it started (or, for a run it didn't start, such as a manual **Run**, from when it first sees it), and doesn't submit another ship-to-shore job while one is running. Ship-to-shore runs longer than an hour are now restarted (#488).
- **Dead rclone FTP mounts are cleaned up:** when the `rclone mount` of an FTP source had died, e.g. after its worker was killed, its mount point failed with "Transport endpoint is not connected". The cleanup didn't count that as a mount, so it didn't unmount it and couldn't delete the temporary directory, and both stayed behind. It's now unmounted first, both when a transfer ends and when orphaned directories are cleaned up (#489).
- **Finalizing a cruise or lowering no longer skips the last run of a transfer that's already running:** finalize runs every transfer one last time, but a transfer that a scheduled run was already copying was skipped as "Transfer is already in-progress", and finalize carried on without its last pass. Finalize now waits for that run to end, then runs the transfer again with the cruise's or lowering's settings. A transfer still running after an hour is skipped: finalize completes and posts an OpenVDM message naming it, and its next scheduled run copies its files (#480).
- **Stop works while a collection system transfer lists its source:** for local and SMB sources, Stop had no effect while the job was building its file list (shown at 5%), which on a large or slow share can take an hour or more. The listing now checks for Stop as it goes. A transfer stopped while listing copies and deletes nothing, keeps the transfer and exclude logs of its last full run, and goes back to Idle. Rsync, SSH and FTP sources are listed with a single command, so they stop once it returns (#473, thanks to @KaarelRaeis-SOI).
- **Killed transfer workers' copies are stopped and their mounts cleaned up:** when Supervisor had to kill a transfer worker that didn't stop in time (e.g. stuck on a slow share), the worker's SMB or FTP mount stayed mounted and its rsync or rclone kept running. The installer now sets `killasgroup=true` for the collection system, cruise data and ship-to-shore transfer workers and both Test Setup workers, so their child processes are killed too. Temporary directories now have the worker's process ID in their name (`openvdm-<pid>-…`), and those whose process has gone are unmounted and deleted when a worker that makes them starts, e.g. when Supervisor restarts a killed one, and by `reboot_reset` (#490). A mount that won't unmount is left in place. Directories from before this change aren't cleaned up. On existing installs, add `killasgroup=true` to those five programs in `/etc/supervisor/conf.d/openvdm.conf` (Ubuntu/Debian) or `/etc/supervisord.d/openvdm.ini` (Rocky/AlmaLinux), then run `supervisorctl reread && supervisorctl update` (#474, thanks to @KaarelRaeis-SOI).

---

## [2.16.2] – 2026-10-11

**Upgrading:** follow "Upgrading from 2.16.1" in [INSTALL.md](INSTALL.md). There's no database update, and the installer doesn't need to be re-run:
- re-copy the `.dist` version of the parsers you use over your copies (`git pull` doesn't update them): `gga`, `dpt`, the other NMEA parsers, and the parsers with direction charts (#410, #416, #418, #419);
- in your plugins, change `DBTParser` to `DPTParser` (#419), and add `'require_checksum': False` to the `parser_options` of any NMEA parser whose instrument doesn't send a checksum (#418);
- copy the updated `bin/build_remote_directory.py.dist` if you use it (#426, #428), and remove the `CollectionSystem:` line from `DEFAULT_POSITION_SOURCES_YAML` in your trackline scripts (#412);
- set `SITETITLE` in `Config.php` to v2.16.2, restart the workers (`supervisorctl restart openvdm:*`) so transfers stop putting SMB and SSH passwords on the command line (#424, #426), and rebuild the data dashboard.

### Added
- **Scripps MetAcq `$WICOR` parser** (`wicor_parser.py.dist`), for SIO's ships, which log MetAcq's underway data with OpenRVDAS (R/V Robert Gordon Sproul and R/V Sally Ride). It reads OpenRVDAS log files of `$WICOR` lines; MetAcq's own `.COR` files aren't supported. It reads the `value,TAGn` pairs by tag, since each ship's MetAcq setup decides which values are written and in what order. A second sensor with the same tag is `<tag>_2`, e.g. `WS_2`. Values flagged out of range, emulated or invalid (digit 7, 8 or 9), and the `-99` and `99999999` markers, are left out and counted in that value's Validity stat. Lines with a bad checksum are rejected.
  - **One output per category:** `category` charts every field of one kind in the file, second sensors included, so each kind is its own data type on the Data Dashboard with only a few series: `air` (air temperature, relative humidity and sea-level pressure), `dew_point`, `precipitation`, `radiation`, `wind_speed`, `wind_direction`, `water_temp`, `tsg`, `oxygen`, `fluorometer`, `optics_chem` (optics and carbonate chemistry) or `usw_system` (underway seawater flow, line pressure, pump and overflow status). `fields` picks the values instead; one of the two is required. The met, radiation, wind and seawater tags in SIO's OpenRVDAS `wicor_params.yaml` can be charted, with their units. The Fahrenheit and knots copies of values, the RH module's air temperature, the station barometer, the uncorrected TSG conductivity, and navigation (position included), depth, gravity, magnetics, winch and CTD values, are left out; other parsers handle the latter.
  - `max_delta_t` (default 60 s) is the longest expected time between lines; longer gaps count against the DeltaT Validity stat, whose name gives the limit, and the DeltaT quality test.
  - The parser isn't listed in `openrvdas_plugin.py.dist`: SIO's ships add it to their own `openrvdas_plugin.py`, one entry per category (#408).
- **Valeport thru-hull SVS parser** (`ssv_valeport_parser.py.dist`), for R/V Sally Ride's Valeport SVS logged by OpenRVDAS (logger `ssv_valeport`): each line is temperature (°C) and sound velocity (m/s) separated by a space, e.g. `21.830 1487.9`, which `ssv_parser` can't read. Charts sound velocity and temperature, with Bounds and Validity stats and quality tests for both (#422).

### Fixed
- **Direction charts near north:** the data dashboard's 1-minute averages took a plain mean of wind direction, heading and course, so readings either side of north (e.g. 359° and 1°) plotted as the opposite direction (180°), a false spike whenever the value crossed north within a minute. `resample_data()` now takes `angle_cols`, which it averages as angles (from the mean sine and cosine) and returns in 0–360°. The `met`, `metpakpro`, `twind`, `mwv`, `wind_gill_wo75`, `mwd`, `hdt`, `vtg`, `gnss`, `hpr`, `pashr` and `psxn23` parsers pass their direction columns, and `wicor_parser` uses it instead of its own averaging. Only the plotted series change; the stats and quality tests come from the raw values, as before. A direction logged as −180–180° is now plotted as 0–360° (#410).
- **Trackline scripts with another collection system:** `build_cruise_tracks.py` and `build_lowering_tracks.py` stopped with `position sources CollectionSystem mismatch: OpenRVDAS != <name>` when run for a collection system not named in their built-in position sources (`OpenRVDAS`, `ROV_OpenRVDAS`), unless given a `--position-sources` file. The `CollectionSystem` key of a position sources YAML is now optional: without it, the sources apply to the collection system the hook names; with it, it must still match. The built-in sources no longer set it (#412).
- **GGA parser and corrupt sentences:** the parser didn't check the NMEA checksum, so sentences that a serial logger had spliced together or cut short were read as positions. Out-of-range ones stopped the whole file (`Latitude must be in the [-90; 90] range.`), and the rest skewed the track, Geographic Bounds and Distance Traveled; on an R/V Sally Ride Hemisphere log, 14% of the GGA lines were corrupt. A GGA line now counts as a bad row unless its checksum is present and matches, it has its 15 fields, its latitude and longitude are `ddmm.mmmm`/`dddmm.mmmm` with `N`/`S` and `E`/`W`, and its altitude units are `M`. `OpenVDMCSVParser.nmea_checksum_ok()` is the shared checksum check (#416).
- **`dpt_parser` read DBT, not DPT:** it's documented as a parser for NMEA DPT (depth) sentences and uses DPT's fields, but it filtered on `DBT`. So DPT logs gave no depth at all, and DBT logs gave their first field, depth in feet, labelled as metres (about 3.3 times too deep). It now reads DPT sentences. The class is renamed `DPTParser`: a plugin that imports `DBTParser` now fails to load until it's changed. DBT sentences aren't read; they'd need their own parser (#419).
- **NMEA parsers and corrupt sentences:** like the GGA parser (#416), the `hdt`, `vtg`, `mwd`, `mwv`, `dbs`, `dpt`, `xdr`, `psxn23`, `psxn24`, `pashr`, `gnss` and `hpr` parsers read whatever a spliced or truncated sentence held; on R/V Sally Ride's Hemisphere log, VTG course over ground reached 24 million degrees and HDT heading 260,188°. A line now counts as a bad row if its checksum doesn't match; where the sentence has a fixed number of fields or fixed unit letters (HDT, VTG, MWD, MWV, DBS, DPT, PSXN,23/24), if those don't match either. A line without a checksum is a bad row too, as for GGA; for instruments that don't send one, set the new `require_checksum` parser option to `False` (`--allow-missing-checksum` on the command line). `OpenVDMCSVParser.check_nmea_sentence()` is the shared check (#418).
- **SMB passwords in transfer error messages:** a failed SMB mount or share listing could show the transfer's password in clear text in the OpenVDM message, the transfer's error status and the Test Setup results, for collection system and cruise data transfers alike. The password was on the `mount` and `smbclient` command lines, and when the command failed without an error message (or `smbclient` timed out), the reason was Python's error text, which includes the command line. The username and password are now passed in a temporary credentials file readable only by its owner (`mount.cifs` `credentials=`, `smbclient -A`), deleted as soon as the command finishes, so they're never on the command line or in `ps`. This also lets an SMB password contain a comma, which split the old mount options. The SSH cruise data transfer now passes its password to `rclone obscure` on stdin, as FTP already did, for the same reason (#424).
- **SSH passwords on the command line:** SSH transfers that log in with a password ran `sshpass -p <password>`, so until `sshpass` started any local user could see the password in `ps`, as could any error text that included the command line. The collection system transfer (source listing and transfer), the ship-to-shore transfer, Test Setup's SSH checks and the macOS check now pass the password to `sshpass -f` in a temporary file readable only by its owner, deleted as soon as the command finishes. `bin/build_remote_directory.py.dist` did the same with SSH and SMB passwords and also wrote them to its debug log; it now uses `sshpass -f` and an `smbclient -A` credentials file (#426).
- **`build_remote_directory.py` did nothing:** the `postSetupNewCruise`/`postSetupNewLowering` hook script compared each transfer's type with strings (`"1"`, `"3"`, `"4"`), but the API returns numbers, so it skipped every collection system. Its commands were broken too: template paths kept the collection system's directory and unreplaced `{cruiseID}`s (`<source_dir>/XBT/{cruiseID}/raw_data` instead of `<source_dir>/RV1001/raw_data`), seed files were copied from the destination instead of the template, and its `smbclient` and `ssh` commands were malformed. It's rewritten:
  - The template is copied with `{cruiseID}` and `{loweringID}` replaced in every directory and file name, as its documentation describes.
  - SMB shares are mounted read-write and copied to like a local directory; SSH servers get `ssh mkdir -p` (or a `test -d` check) and `rsync --ignore-existing`, using the transfer's key or password (`sshUseKey`), and the workers' timeouts and host-key options.
  - Files that already exist are never overwritten, so it can be run again; the source directory must exist unless `-s` is given; a source directory with a wildcard is an error.
  - It exits with status 1 if any collection system failed, instead of always 0 (#428).

## [2.16.1] – 2026-10-10

**Upgrading:** follow "Upgrading from 2.16.0" in [INSTALL.md](INSTALL.md):
- update the database with `database/openvdm_2160_to_2161.sql` (#389);
- copy the updated `.dist` files you use over your copies: the CTD profile parser, `build_cruise_tracks.py` and `build_lowering_tracks.py` (keeping your own position sources), and the new `plot_ctd_casts.py` if wanted;
- change your trackline hooks to the new option names and remove `-u`; the `Tracklines` extra directory they write to must exist and be enabled;
- set `SITETITLE` in `Config.php` to v2.16.1, restart the workers (`supervisorctl restart openvdm:*`), and rebuild the data dashboard to add the new CTD tests and stats to existing casts.

### Added
- **CTD profile quality tests** for problems that used to pass silently:
  - `XMLCON NMEA Position`: the deck unit is set to append the NMEA position to each scan;
  - `HEX Header Position` and `HEX Scan Positions`: the `.hex` header and scans have positions;
  - `HEX Lost Scans`: gaps in the scans' modulo counter;
  - `Ranges`: temperature, conductivity, salinity and pressure within plausible limits, with a `<Variable> Validity` stat for each. The `ranges` parser option (`--<variable>Range` on the command line) changes the limits, e.g. for fresh water (#368).
- **Queue an MD5 summary update for files a hook or script writes** into the cruise directory, which no transfer or data dashboard job lists: `OpenVDM.update_md5_summary()` in Python, or `utils/update_md5_summary.py FILE... [--deleted FILE...] [-c/--cruise-id ID] [--wait]` on the command line. Paths are relative to the cruise directory, or absolute inside it (#373, #398).
- **CTD profile plots in an extra directory:** `bin/plot_ctd_casts.py.dist`, run as a `postCollectionSystemTransfer` hook (example in `openvdm.yaml.dist`), saves a PNG plot of each new or updated cast, or of a cast whose `.xmlcon` arrives later, in an extra directory (`CTD_Plots` by default). The plots are part of the cruise, owned by the warehouse user and added to the MD5 summary. `--all --collection-system <name>` re-plots every cast. Its options: `-e/--extra-directory`, `--collection-system`, `-c/--cruise-id`, `--all` (#398). The script needs matplotlib (not in `requirements.txt`) and exits with a message if it's missing (#372).

### Changed
- **CTD profile plot header:** the Date is the cast's start date (`System UTC`), the Cast is the file's basename, and Depth is the cast's maximum depth calculated from pressure, left out when it can't be calculated. They had come from `** Date:`, `** Cast:` and `** Bottom Depth:` header lines, which most ships don't write that way (#376).
- **CTD profile plot position:** the plot header gives the cast's position in decimal degrees (`Position: lat 27.61917, lng -93.86167`): the header's NMEA position, else the first scan's. It's left out when the cast has no position (#379, #381).
- **Post-hook failures say why:** the OpenVDM message for a failed hook command now gives the command's name, exit status and the end of its error output (stderr, or stdout if that's empty), instead of only its command line. Message titles and bodies are now shown as text on the Messages page and in the message list, not as HTML (#378).

### Fixed
- **Cruise data exclusions for paths saved with a trailing `/`:** a collection system or extra directory whose destination directory ended in `/` (saved before the forms started removing it, #96) gave an exclusion such as `Sensors/Example//**`, which excluded nothing, so cruise data transfers copied it anyway. `database/openvdm_2160_to_2161.sql` removes the trailing `/` from existing records (root paths, empty values and NULL are left as they are). Start running transfers again afterwards so they rebuild their filters (#389).
- **Trackline scripts' output folder:** `build_cruise_tracks.py` and `build_lowering_tracks.py` crashed when there was no `Tracklines` extra directory, used its `destDir` without filling in `{cruiseID}` and `{loweringDataBaseDir}`, and wrote to it when disabled. They now exit with a message when it's missing, disabled or has no folder; `build_cruise_tracks.py` refuses a per-lowering one. `build_lowering_tracks.py` puts the tracklines in the lowering when `Tracklines` is a lowering-level extra directory, where OpenVDM creates it, not in the cruise. `-e/--extra-directory NAME` writes to another extra directory; it can't be used with `-o` (#401).
- **Tracklines in the MD5 summary:** the trackline files written to an extra directory are queued for the cruise's MD5 summary (new or updated); a failed update exits 1 with a message. They always belong to the warehouse user; `-u/--username` now applies only to `-o` output, which still isn't added to the summary (#401).
- **Trackline scripts share their code:** the code common to both scripts is now in `server/lib/tracks.py` (as in 2.17, #394), so future fixes arrive with an OpenVDM update instead of a new `.dist` copy. The scripts take the 2.17 option names: `--no-combine`, `--kml-only`, `--geojson-only`, and `--position-sources` for `--config_file` (cruise) or `--gps-sources` (lowering). The sources YAML's list can be called `PositionSources` (`GPSSources` still works). The 2.16.0 names `--no_combine`, `--kml_only`, `--geojson_only`, `--config_file`, `--gps-sources` and `-u/--username` still work but print a deprecation warning, and post it as an OpenVDM message (`<script> uses deprecated options`, posted again only after it's been read): they will be removed in 2.17, so change your `openvdm.yaml` hooks to the new names and drop `-u` (#401).
- **`openvdm.yaml.dist`:** removed the `postCollectionSystemTransfer` example for `bin/r2r_nav_manager.py`, which doesn't exist (#401).

---

## [2.16.0] – 2026-09-28

**Highlights**
- **FTP Server transfers**, for collection system sources and cruise data destinations.
- **Depth profile charts**, and parsers for **Sea-Bird SBE 9plus CTD** and **MK21 XBT** casts, with each cast's position on the map.
- **Transfers report failures**: a failed rsync or rclone transfer, or a source that can't be listed, no longer passes. With Sync from source on, an unlistable source had emptied the destination.
- **Keyless basemaps** (CARTO now needs an API key), tracks colored by data type, and point markers.
- **Installer**: tested with fresh installs and 2.15.8 upgrades on Rocky Linux and AlmaLinux 9 and 10, and Ubuntu 22.04 and 24.04. Safer re-runs, and step-by-step upgrades from 2.14 and 2.15.

**Upgrading:** follow "Upgrading from 2.15" (or "from 2.14") in [INSTALL.md](INSTALL.md):
- set aside `Config.php`, `openvdm.yaml` and `datadashboard.yaml`, re-run the installer, and merge your settings back into the 2.16 files;
- update the database with `database/openvdm_215_to_216.sql`;
- copy the updated `.dist` files you use over your copies:
  - the GeoTIFF, TSG45, HPR and GNSS parsers;
  - the ROV OpenRVDAS plugin (keep `SEALOG_SERVER_URL` and `SEALOG_JWT`);
  - `bin/build_remote_directory.py`;
  - `custom1.js`;
- in your own `datadashboard.yaml`, remove `- lowering` from the Position tab's `jsArray`, and add `charts-zoom` to any Lowering tab;
- rebuild the data dashboard.

The detailed notes for each change are in the [full 2.16.0 changelog](https://github.com/OceanDataTools/openvdm/blob/f1d28e7d83cbc2e1b95d6d7e4b51f454796cdd55/CHANGELOG.md#2160--2026-09-28) and the linked issues.

### Added
- **FTP Server transfers**:
  - collection system sources are mounted with `rclone mount` and copied with rsync, as for SMB;
  - cruise data destinations are copied with rclone, as for SSH;
  - the server field takes `host[:port]`;
  - plain FTP only, not FTPS;
  - needs the database update. The installer adds `fuse3` (#17, #199).
- **Depth profile charts** (`visType: json-profile`, with optional `depthSeries` and `profileSeries`) on default and lowering tabs and the main page (#274). The inverted charts (`json-inverted`, `json-reversedY-inverted`) work again (#275).
- **Sea-Bird SBE 9plus CTD parser and plugin** (`ctd_profile_parser.py.dist`, `ctd_plugin.py.dist`), based on code by Oscar Garcia (CSIC):
  - pressure, temperature, conductivity, salinity and depth, matching Sea-Bird's own data conversion;
  - the cast's geographic bounds;
  - its position on the map (`ctd-position`);
  - optional PNG plots (#286, #290, #292, #304, #324).
- **MK21 XBT parser and plugin** (`xbt_parser.py.dist`, `xbt_plugin.py.dist`), built on Peter Shanks' (AADC) xbt-edf-qc library:
  - QC'd temperature and sound velocity profiles, and launch positions (`xbt-position`);
  - the library isn't in `requirements.txt`, and the sample data install adds it (#300).
  - The position data types have no stats, and show times as ISO 8601 UTC (#314, #320).
- **Plugin API**: optional `get_source_files(filepath)` to re-parse a related file, e.g. a CTD cast when its `.xmlcon` arrives (#288); `format_iso8601()` in `openvdm_plugin.py` (#320).
- **Maps show GeoJSON points** as circle markers with property popups. Point data types get no Latest Position or Start/End Positions checkbox (#292, #316, #322).
- **New installs' default cruise** matches the sample data (Gulf of Mexico) (#293).

### Changed
- **Basemaps**:
  - CARTO is replaced by keyless OpenStreetMap, Esri and GMRT layers, with label and seamark overlays;
  - all maps share one tile-layer helper in `mapBaseLayers.js`;
  - sites with their own `custom1.js` update it from `custom1.js.dist` (#121, #298).
- **Map tracks** are drawn in the chart palette's colors, one per data type (#195).
- **The data dashboard leaves out what has nothing to show**:
  - on the Data Quality tab, files without stats or quality tests;
  - on the other tabs, cards with no files (#310).
  - Rebuild Data Dashboard deletes dashboard files that are no longer in the manifest (#318).
- **Transfer forms**:
  - a Transfer Type dropdown and example placeholders (#226, #227);
  - a `:` in a cruise data Destination Directory (an rclone remote) is allowed only for Local Directory (#199).
- **More system and NAS folders and files are ignored by default** (`lost+found`, recycle bins, snapshots, Office lock files, …), and they're skipped while listing the source (#265).
- **SSH-key transfers** use the key ssh would use (`~/.ssh/config`, or root's default keys), not only `id_rsa` (#340).
- **Installer**:
  - builds the web app as the OpenVDM user, with nvm in that user's home on Debian/Ubuntu, and runs `composer install --no-dev` (#130, #183);
  - on Debian/Ubuntu, installs PHP 8.3 (8.5 on Ubuntu 26.04, the only version there); uses Python 3.11–3.14 (#352);
  - creates root's SSH key with the system's default type, and relabels it for SELinux (#340);
  - installs the kernel modules for `cifs` and `fuse` when they're missing (#356);
  - defaults the OpenVDM user's database password to root's, and the Supervisor password to that user's (#344).
  - With sample data, it also sets up a local FTP server, turns on lowering components, and sets up a sample lowering and the example Lowering tab (#200, #201, #272).
- **Dependencies**: pandas 2.3.3 (#330); js-cookie 3.0.8, moment-timezone 0.5.x, and moment as a direct dependency (#128, #181). Bootstrap 3's `npm audit` finding remains (#178).
- **Removed**:
  - the DBS parser's unused `no_mag` option; site plugins passing it get a `TypeError` (#147);
  - the unused `OpenVDM.get_logfile_purge_timedelta_str()` (#169).
- **Development**: ESLint, `php -l` and PHPStan run in the pre-commit hooks; pylint is fixed; docstrings across `server/` (pdoc). No effect on running installs (#128, #130, #131, #132, #135, #140, #141, #143, #144, #160, #161).
- **INSTALL.md**: step-by-step upgrades from 2.14 (in place, or on a fresh OS) and from 2.15 (#326, #338, #354).

### Fixed
**Transfers**
- Failed rsync and rclone transfers are no longer reported as successful. The reason includes the tool's error and the first failing file (#230, #237).
- A source that can't be listed (rsync, SSH, SMB, FTP, local) fails the transfer instead of passing with no files. With Sync from source on, that had emptied the destination (#206, #238, #264, #284).
- Cleanup no longer deletes files through an SMB or FTP share that's still mounted (#207).
- A collection system transfer that fails partway still processes the files it copied (#239).
- **rsync cruise data transfers**:
  - copied nothing (#249);
  - broke on subdirectory paths (#228);
  - couldn't use `/` as the destination (#247);
  - Test Setup left a `write_test.txt` behind (#233).
- Cruise data Test Setup now tests every rclone remote type, and its messages are clearer (#165, #166, #179).
- An SSH password was logged in plain text at debug level (#240).
- A password typed before Test Setup was lost on Update (#119).

**Data dashboard and parsers**
- Pages returned HTTP 500 once the Messages table grew large (#123).
- **GeoTIFF**:
  - overlays were misplaced for files not in lat/lon, and Geographic Bounds were mislabelled (#138, #158);
  - TiTiler layers didn't show on lowering tabs (#298).
- Lowering tabs' maps and charts hadn't loaded since 2.14, and the Position tab logged `Map container is already initialized`. Lowering-tab charts now match the default tabs (#185, #278).
- **Parsers**:
  - HPR and GNSS gave no output (#152);
  - TSG45 failed when files with and without an SBE 38 were parsed together (#146);
  - time cropping failed (#149);
  - the ROV OpenRVDAS plugin couldn't run (#150);
  - `round_data()` failed without a precision (#168).
- **Smaller dashboard fixes**:
  - a data type's stats were merged by position, not name (#306);
  - the page jumped when a chart was redrawn (#302);
  - file names wrapped in narrow cells (#280, #282);
  - the map marker shadow returned 404 (#193);
  - one plugin's import failure crashed the whole rebuild (#191).
- The Configuration page broke after Setup New Lowering (#336). Leftover debug output is removed (#308, #312).
- PHP warnings and deprecation notices (#125, #132, #135).

**Workers and installer**
- Update MD5 Summary failed when the cruise had no summary yet (#348).
- **Pre-2.15.5 `openvdm.yaml` files**: `KeyError: 'transferPublicData'`, and workers without `workerApiKey` got no transfer passwords (#187). Worker crash messages now name the real file and line (#187).
- The lowering base directory is created from New Cruise. A failed step is no longer reported as both Fail and Pass (#189).
- Error messages showed a tuple for an invalid transfer or task ID (#167). `bin/build_remote_directory.py` made directories with the wrong permissions (#164).
- **Installer**:
  - a venv made with another Python version is rebuilt (#328);
  - a 2.14 upgrade could be left on 2.14's code, and error checks didn't stop the install (#334);
  - a stale `composer.lock` warning (#346);
  - a `mysql:8.0` module error on RHEL 9 (#350);
  - failed setup steps are now reported (#212).

---

## [2.15.8] – 2026-09-19

### Fixed
- Fix cruise data transfer connection test passing when a required local destination mountpoint is unmounted, and fix an `UnboundLocalError` on the equivalent active-transfer validation path (#112)
- Fix collection system transfer ownership/permissions failure being reported as both Fail and Pass and the job continuing anyway; fix a malformed (non-f-string) reason string in `set_owner_group_permissions` (#114)
- Fix collection system transfer destination ownership/permissions being skipped based on the source directory's mountpoint flag instead of always being applied, since the destination is never itself a mountpoint for CST (#116)

---

## [2.15.7] – 2026-09-12

### Fixed
- Clarify the "Incorrect Filenames Detected" panel: it now switches to a danger-styled panel with a tooltip only when incorrectly named files are actually present, making clear those files were not transferred into the cruise data directory (#109)

---

## [2.15.6] – 2026-09-04

### Fixed
- Fix `stop_job` selecting the first running cruise data transfer or scheduled task with a nonzero PID instead of the one matching the requested PID, which could stop the wrong job (#104)
- Fix cruise data transfer exclusion lists going stale during long-running rclone transfers: lowering-level excluded collection systems, extra directories, and lowering config files are now matched with a wildcard on the lowering ID instead of an explicit list of lowerings known at transfer start, so lowerings created mid-transfer are still excluded (#103)

---

## [2.15.5] – 2026-08-19

### Fixed
- Fix data dashboard manifest incorrectly dropping entries when a single raw data file is processed into multiple dashboard data types (e.g. a plugin running more than one parser against the same file); the incremental update and removal logic now keys on raw file + data type instead of raw file alone
- Fix `FutureWarning` from deprecated `DataFrame.swapaxes` in the GGA parser's gap-splitting logic

### Changed
- Dependency versions updated to latest safe patch/minor releases

---

## [2.15.4] – 2026-07-23

### Changed
- Dependency versions updated to latest safe patch/minor releases
- Install script now aborts with a clear error if building gearmand/libgearman from source fails on RHEL-based installs, instead of continuing with a broken PHP-gearman build

### Fixed
- Fix wildcard source directory expansion for SSH Server collection system transfers: a misplaced `--protect-args` flag broke the remote directory listing
- Failed remote directory listings during wildcard expansion (rsync/SSH) are no longer silently reported as "no directories matched"; the underlying connection/command error is now logged

---

## [2.15.3] – 2026-06-23

### Fixed
- `postFinalizeCurrentCruise` hooks now run before Cruise Data Transfers so files they produce are included in transfers (closes #102)
- Fix PHP warning when `DATA_ROOT` is unreadable by the web server (`scandir` now guarded with `is_readable`)
- Fix `chcon` errors on SELinux-disabled systems or NFS-mounted `DATA_ROOT`
- Enable `httpd_use_cifs` SELinux boolean on RHEL-based installs to allow Apache to read SMB-mounted directories
- Set SELinux context on `/var/log/openvdm` so Apache can read transfer logs on RHEL-based installs

---

## [2.15.2] – 2026-06-19

### Changed
- Migrate `build_lowering_tracks` and `build_overlay_layers` workers to `build_cruise_tracks` architecture
- Migrate legacy parsers to `read_lines_with_timestamps` architecture (closes #100)

### Fixed
- Fix install script for Ubuntu 26.04: dynamic PHP version detection and MySQL fallback

---

## [2.15.1] – 2026-06-09

### Fixed
- CDT SSH `destDir` normalizer no longer strips the required leading slash from absolute remote paths
- CDT add form now preserves the selected transfer type after an inline connection test
- Fixed undefined array key errors on CST and CDT add form initial load
- Fixed copy-paste error in CDT form page guide text
- 'Destination Directory is mountpoint?' check is no longer shown for non-local CDT transfer types

---

## [2.15.0] – 2026-06-07

### Added
- Wildcard glob support in collection system transfer source directories (issue #57)
- Database backup/restore utility script at `bin/db_backup_restore.py.dist` (issue #98)
- AlmaLinux/Rocky/RHEL 10 and Ubuntu 26.04 (Resolute) install support
- Unified install script `utils/install-openvdm.sh` replacing the two platform-specific scripts
- `workerApiKey` shared secret: install script now generates a key and injects it into both `openvdm.yaml` and `Config.php`; key is preserved across re-runs and when 3rd-party tools depend on it

### Changed
- Transfer logs relocated from inside the cruise data directory to `TRANSFER_LOG_DIR` (default `/var/log/openvdm`); database migration removes the `Transfer_Logs` extra directory entry
- Dependency versions updated to latest safe patch/minor releases
- All server-side Python files now use pdoc-compatible inline documentation with Google-style docstrings (issue #97)

### Fixed
- **Security:** Credential fields (`rsyncPass`, `smbPass`, `sshPass`) are now stripped from all CST/CDT/Warehouse API responses unless the request carries a valid `X-Worker-Token` header (issue #99)
- **Security:** CST and CDT edit forms no longer pre-populate password inputs via `value=`; blank submit preserves the stored credential (issue #99)
- **Security:** Fixed SQL injection, command injection, and XSS vulnerabilities
- **Security:** `errorlog.html` permission changed from `0777` to `0664` with Apache group ownership; MySQL root password no longer written to a world-readable `/tmp` file during install; preferences file locked to `0600` after write
- SMB version detection no longer incorrectly relies on the `mount` command output (issue #94)
- Improved error detail surfaced from worker crash reports and connection test failures (issue #94)
- Auto-correct server/path syntax, trim whitespace, and handle rclone destinations in transfer forms (issue #96)
- Progress tracking fixed to prevent values exceeding 100% or going backwards (issue #95)
- PHP 8.2 compatibility fixes
- Fixed HY093 PDO parameter name collision in message search queries
- Read-only warehouse config fields are now preserved on validation error re-render
- Fixed KeyError crashes when credential fields are absent from API responses
- Fixed rsync and Samba sample data setup on RHEL/AlmaLinux 10
- Various AlmaLinux/Rocky/RHEL 10 install fixes (gearmand source build, rsyncd service, php-fpm restart, IPv6 loopback)

---

## [2.14.1] – 2026-03-04

### Fixed
- Ubuntu install script now works for both 22.04 and 24.04
- Install Python 3.12 via deadsnakes PPA on Ubuntu 22.04 for package compatibility
- Install script bugs: invalid package reference, missing `mysql-server`, samba idempotency, `transferPublicData` typo, `mysql_native_password` compatibility, dynamic `CODENAME` detection

---

## [2.14.0] – 2026-03-03

### Added
- New and updated instrument parsers: DBS, DBT, HDT, SV, SBE38, SBE45, XDR, PSXN-23, fluorometer, flowrate, Gill anemometer, MWD, MWV, SVP/SSV
- OpenRVDAS plugin
- GeoJSON `combine_geojson_files` now handles both legacy and new dashboard formats
- TimeSpan syntax support in KML output
- ISO 8601 timestamps in data dashboard outputs (replaced epoch values)

### Changed
- Reduced data dashboard JSON file sizes by removing pretty-printing
- Renamed `svp_parser` to `ssv_parser` for accuracy

### Fixed
- Restored Data Quality Dashboard functionality
- Fixed incorrect conditional logic for rsync destination paths
- Fixed post-hook commands being overwritten on repeated calls
- Security: updated `urllib3`

---

## [2.13.2] – 2025-11-05

### Fixed
- Fixed progress percentage tracking regression
- Fixed collection system transfer filter logic

---

## [2.13.1] – 2025-10-26

### Fixed
- Synology `@eaDir` metadata directories are now correctly ignored during transfers
- Various minor bug fixes

---

## [2.13.0] – 2025-10-14

### Added
- Configurable date display in UI via `SHOW_DATES_IN_UI` flag (issue #83)
- Expanded cruise metadata panel showing all cruise metadata fields

### Changed
- Standardized API controller responses and code style
- Removed dates from page header; moved to configurable metadata panel

### Fixed
- Bug fix for issue #84 (cruise metadata display)

---

## [2.12.0] – 2025-10-06

### Added
- SSH-based cruise data transfers now use rclone (issue #75)
- rclone added to install scripts
- Pre-finalized task support for lowerings
- Cruise data transfer execution can be triggered from the scheduler
- Improved post-hook task logic with better task monitoring

### Changed
- Job status percentage values adjusted for accuracy
- Logging message format improvements

### Fixed
- Cruise end date now correctly set when finalizing a cruise
- Fixed scheduler issue that could double-submit jobs
- Fixed rclone remote name generation from SSH hostname

---

## [2.11.0] – 2025-08-19

### Added
- rclone support for ship-to-shore transfers (issue #72)
- Post-hooks worker for automated task chaining
- Write access test for rsync-server CDT destinations
- Exclude logfiles now visible in the WebUI
- Skip empty files/directories option for rsync transfers
- Connection utilities extracted into `server/lib/connection_utils.py`

### Changed
- Major refactor of all Gearman workers for clarity, consistency, and maintainability
- Standardized task name constants across all workers
- Improved logging throughout (f-strings, consistent format, reduced noise)

### Fixed
- Workers now correctly return `Ignore` instead of `Fail` when nothing to do
- Fixed default ignore patterns for rsync partial files and system files
- Fixed directory ownership setting for local transfers
- Fixed bug where jobs set tasks to idle when they should have been ignored

---

## [2.10.1] – 2025-07-12

### Fixed
- Resolved issue #64 (collection system transfer path bug)

---

## [2.10.0] – 2025-04-30

### Added
- TiTiler-based GeoTIFF parser with support for both traditional and TiTiler formats
- Shorthand date/time notation in source/destination directory templates (issue #61)
- Transfer log purging
- Build overlay layers utility script (`build_overlay_layers.py`)
- Ability to skip mapping tiles generated by the data dashboard

### Changed
- Major refactor of collection system transfer worker: unified all transfer types into a single transfer function (issue #66)
- Replaced bower with npm for JavaScript dependency management (leaflet, chart.js, jQuery)
- jQuery updated to v3; improved modal reliability (issue #60)
- UI layout improvements across collection system and cruise data transfer config pages
- Cruise data transfer exclusions changed from dropdowns to checkboxes

### Fixed
- Fixed SMB transfer source directory path calculation
- Fixed file path prefix stripping when building file lists
- Fixed edge case where a deleted transfer config could crash a queued job
- Fixed modals not always appearing on first click (issue #60)
- Fixed `setting 'transferPublicData' to False` no longer creates `From_PublicData` directory

---

## [2.9.8] – 2025-01-19

### Added
- MacOS (Darwin) detection for SSH-based transfers to handle `rsync` flag incompatibilities
- Abstracted MD5 hashing via `hashlib` for FIPS-compliant systems
- Trackline build script improvements and updated default dist files
- Rocky Linux install script improvements

### Fixed
- Divide by zero error in transfer progress calculation (issue #53)
- Bug related to issue #46 (transfer logic edge case)
- Install script cleanup

---

## [2.9.7] – 2024-08-22

### Added
- Favicon added to web UI

### Fixed
- Disabled `chown` when CDT destination is a mount point (avoids permission errors)
- Fixed GeoTIFF parser
- Fixed EM302 plugin

---

## [2.9.6] – 2024-06-15

### Changed
- Default install location changed from `/vault` to `/data`
- Message search now also searches `messageBody` text

### Fixed
- Fixed rsync include/exclude list file writing due to upstream rsync bug
- Fixed message pagination so search works across multiple pages

---

## [2.9.5] – 2024-04-13

### Added
- Message title search capability in the web UI
- Node.js now installed via NVM instead of nodesource

### Changed
- Updated TSG and other default parsers
- Improved log messages to include transfer names
- `build_remote_directory` script: corrected variable assignment

---

## [2.9.3] – 2023-12-03

### Changed
- Updated Node.js install method in install script

---

## [2.9.2] – 2023-11-03

### Fixed
- Bug fixes discovered during R/V Sally Ride deployment

---

## [2.9.1] – 2023-08-17

### Added
- Automatic lowering end date update when finalizing a lowering for the first time (issue #34)
- Additional end-of-lowering hooks

### Changed
- Migrated leaflet and chart.js from bower to npm
- Removed ESRI Ocean basemap (deprecated); switched to GMRT

### Fixed
- Fixed PublicData path definition timing — path is now only defined when PublicData transfer is enabled
- Fixed rsync-server-based collection system transfers
- Fixed database error on larger transfer jobs

---

## [2.9.0] – 2023-05-15

### Added
- Ubuntu 22.04 install script
- Lowering directory worker and associated DB schema
- Start/End Port fields in cruise configuration
- `--remove-source-files` rsync option for collection system and ship-to-shore transfers
- Timeout added to rsync server connection tests

### Changed
- PublicData directory definition moved from database to `Config.php`
- Config filenames moved to database for flexibility
- Refactored parsers to support optional header records
- Significant code cleanup and refactoring across cruise, lowering, and collection system workers

### Fixed
- Fixed web routing issues introduced during refactor
- Fixed `data_dashboard` worker crash when root directory checked
- Various bug fixes discovered on R/V Revelle (RR2212)

---

## [2.8.0] – 2022-07-12

### Added
- `--remove-source-files` rsync flag support in cruise data transfer UI
- Start/End Port definitions in cruise metadata

### Changed
- PublicData end-of-cruise behavior revised
- Default install location changed from `/vault/FTPRoot` to `/vault`

### Fixed
- Fixed SSH-based cruise data transfers
- Fixed end-of-cruise task logic
- Various bug fixes from R/V Odyssey deployment

---

## [2.7.0] – 2022-03-12

### Added
- Zoom and pan functionality for data dashboard charts (Chart.js integration)
- Customizable chart colors via `chartColors.js`
- Profile data display support in data dashboard
- Inverted X/Y chart display option
- DBT and DBS NMEA parsers
- MapProxy install instructions added to install script

### Changed
- Cruise data transfer configuration UI redesigned — exclusions now use checkboxes
- Option to include/exclude OVDM system files from cruise data transfers
- ExtraDirectories, CruiseDataTransfers, and ship-to-shore transfer index pages now sort by long name

### Fixed
- Fixed spaces in SSH source directory names for collection system and cruise data transfers
- Fixed sorting on CollectionSystemTransfers configuration page
- Fixed remaining hard-coded "Cruise" references

---

## [2.6.10] – 2022-01-19

### Added
- `build_remote_directory.py` utility with lowering support (`-l` flag)
- NMEA PSXN-23 and PSXN-24 parsers
- SBE38 instrument parser
- Updated PAR2, SBE45, and other default parsers

### Changed
- Collection system filter logic now validates timestamp before filtering

### Fixed
- Fixed timezone handling in staleness logic
- Fixed blank password support in transfers
- Fixed staleness date parsing crash when cruise/lowering end date is undefined

---

## [2.6.9] – 2022-01-05

### Added
- Rocky Linux 8.4 install script
- Config setting to disable transfer of PublicData to cruise directory

### Fixed
- Fixed cruise data transfers where `destDir` contained `{cruiseID}`
- Divide by zero bug fix in cruise size calculation
- Fixed header styling when file size errors occur

---

## [2.6.8] – 2021-11-02

### Added
- Configurable custom staleness time per collection system transfer

### Fixed
- Hotfix: mis-formatted date string in staleness logic

---

## [2.6.7] – 2021-10-21

### Added
- SSH collection system and cruise data transfers now handle spaces in source/destination directory names
- Added profile data display to data dashboard
- Added inverted chart support
- Added DBT and DBS parsers

### Changed
- Config index pages for ExtraDirectories, CruiseDataTransfers, and ship-to-shore now sort by long name

### Fixed
- Fixed remaining hard-coded "Cruise" label references
- Fixed sorting on collection system transfer config page

---

## [2.6.6] – 2021-09-16

### Fixed
- Fixed rsync stdout/stderr output parsing and message handling
- Fixed subprocess communication to prevent lost stdout messages
- Fixed bug where detecting an in-progress transfer incorrectly set it to idle

---

## [2.6.5] – 2021-09-11

### Added
- Filter for rsync partial files (`.filepart`)
- Configurable label for the "Cruise" concept throughout the UI

### Fixed
- Fixed long-standing variable naming issue
- Various JavaScript fixes

---

## [2.6.4] – 2021-08-22

### Added
- API route for retrieving combined stats for a data type

### Fixed
- Fixed MD5 summary worker bug in filename handling
- Fixed cruise worker directory and file passing logic
- Hot fix for cruise data transfer failures

---

## [2.6.3] – 2021-06-17

### Fixed
- Install script bug fixes

---

## [2.6.2] – 2021-05-30

### Fixed
- Initialization errors in lowering and lowering_directory workers
- Bug fixes from R/V Atlantic Explorer install
- Lint and code style fixes

---

## [2.6.1] – 2021-05-25

### Fixed
- Fixed lowering parent directory not being created correctly
- Fixed directory name construction for lowering transfers
- ASCII filepath validation added to file filtering
- Install script fixes (added missing library)

---

## [2.6.0] – 2021-02-16

Initial tagged release.
