/**
 * Google Apps Script Webhook for VFX Pipeline Hub (Interactive Table & Thumbnail Support)
 *
 * Setup Instructions:
 * 1. Open your Google Sheet in your web browser.
 * 2. In the top menu, go to: Extensions > Apps Script.
 * 3. Delete any default code in the editor, paste this entire file, and click the Save disk icon.
 * 4. In the function dropdown at the top, select 'authorizeGoogleDrive' and click 'Run'.
 *    - Google will show an 'Authorization Required' dialog.
 *    - Click 'Review permissions' -> choose your account -> click 'Advanced' -> 'Go to VFX Pipeline Hub (unsafe)' -> 'Allow'.
 *    - (This is the one-time step that grants Google Drive access so thumbnails can be saved into your Drive).
 * 5. Click the blue 'Deploy' button (top right) > 'New deployment'.
 *    - If already deployed previously, click: Deploy > Manage deployments > Edit (pencil) > Version: New version > Deploy.
 * 6. Under 'Select type', click the gear icon and choose 'Web app'.
 * 7. Set 'Description': "VFX Pipeline Hub Sync"
 * 8. Set 'Execute as': 'Me'
 * 9. Set 'Who has access': 'Anyone' (so Python can communicate without OAuth token refreshes).
 * 10. Click 'Deploy' and copy the 'Web app URL' (ends in /exec).
 * 11. In VFX Pipeline Hub, open 'Project Settings > Cloud Sync' and paste the Web app URL into 'Google Sheet Webhook'.
 */

var SCRIPT_VERSION = 5;

var BUILTIN_HEADERS = {
  "Shot ID": true,
  "Clip Name": true,
  "Thumbnails": true,
  "Duration": true,
  "FPS": true,
  "Handles": true,
  "Start TC": true,
  "End TC": true,
  "Status": true,
  "Assign": true,
  "Notes": true
};

var DEFAULT_STATUS_OPTIONS = [
  { name: "Pending", color: "#5A5A58" },
  { name: "WIP", color: "#B88B28" },
  { name: "Review", color: "#2383E2" },
  { name: "Approved", color: "#2E7D5B" },
  { name: "Final", color: "#3A8E82" },
  { name: "Omit", color: "#C24E2D" }
];

function onOpen() {
  SpreadsheetApp.getUi()
    .createMenu("VFX Pipeline")
    .addItem("Authorize Google Drive & Test Folder", "authorizeGoogleDrive")
    .addToUi();
}

/**
 * One-click authorization & diagnostic test function for Google Drive.
 */
function authorizeGoogleDrive() {
  var ui = SpreadsheetApp.getUi();
  try {
    var sheet = SpreadsheetApp.getActiveSpreadsheet().getActiveSheet();
    var meta = readMetadata(sheet);
    var pName = meta.project || "VFX_Project";
    var folder = getOrCreateThumbnailsFolder(pName);
    ui.alert(
      "Google Drive Connected!",
      "Google Drive access is authorized!\n\n" +
      "Thumbnail Folder: " + folder.getName() + "\n" +
      "Folder Link: " + folder.getUrl() + "\n\n" +
      "You can now push thumbnails directly from VFX Pipeline Hub.",
      ui.ButtonSet.OK
    );
  } catch (err) {
    ui.alert(
      "Authorization Required",
      "Google Drive could not be accessed:\n" + err.toString() + "\n\n" +
      "Please run this function from the Apps Script editor once to approve Drive permissions.",
      ui.ButtonSet.OK
    );
  }
}

function doGet(e) {
  var action = (e && e.parameter && e.parameter.action) ? e.parameter.action : "get_meta";
  var sheet = SpreadsheetApp.getActiveSpreadsheet().getActiveSheet();

  if (action === "get_meta") {
    var meta = readMetadata(sheet);
    return ContentService.createTextOutput(JSON.stringify(meta)).setMimeType(ContentService.MimeType.JSON);
  } else if (action === "get_all") {
    var data = readAllShots(sheet);
    return ContentService.createTextOutput(JSON.stringify(data)).setMimeType(ContentService.MimeType.JSON);
  } else if (action === "test_drive") {
    try {
      var folder = getOrCreateThumbnailsFolder("VFX_Test");
      return ContentService.createTextOutput(JSON.stringify({
        success: true,
        script_version: SCRIPT_VERSION,
        folder_id: folder.getId(),
        folder_name: folder.getName(),
        folder_url: folder.getUrl()
      })).setMimeType(ContentService.MimeType.JSON);
    } catch (err) {
      return ContentService.createTextOutput(JSON.stringify({
        success: false,
        script_version: SCRIPT_VERSION,
        error: err.toString()
      })).setMimeType(ContentService.MimeType.JSON);
    }
  }

  return ContentService.createTextOutput(JSON.stringify({ success: false, error: "Invalid action" })).setMimeType(ContentService.MimeType.JSON);
}

function doPost(e) {
  try {
    var contents = e.postData.contents;
    var payload = JSON.parse(contents);
    var sheet = SpreadsheetApp.getActiveSpreadsheet().getActiveSheet();

    if (payload.action === "push") {
      var result = writeShotsAndDashboard(sheet, payload);
      var resp = {
        success: true,
        script_version: SCRIPT_VERSION,
        message: result.driveError ?
          ("Shots updated, but Google Drive thumbnail error: " + result.driveError) :
          "Sheet updated successfully",
        last_modified: payload.last_modified,
        thumbnails_uploaded: result.thumbCount || 0,
        thumbnails_reused: result.reusedCount || 0,
        thumbnails_preserved: result.preservedCount || 0
      };
      if (result.driveError) {
        resp.drive_error = result.driveError;
      }
      return ContentService.createTextOutput(JSON.stringify(resp)).setMimeType(ContentService.MimeType.JSON);
    }

    if (payload.action === "push_thumbs") {
      var thumbRes = writeThumbnailBatch(sheet, payload);
      var tResp = {
        success: true,
        script_version: SCRIPT_VERSION,
        thumbnails_uploaded: thumbRes.thumbCount || 0,
        thumbnails_reused: thumbRes.reusedCount || 0
      };
      if (thumbRes.driveError) {
        tResp.drive_error = thumbRes.driveError;
      }
      return ContentService.createTextOutput(JSON.stringify(tResp)).setMimeType(ContentService.MimeType.JSON);
    }

    return ContentService.createTextOutput(JSON.stringify({ success: false, error: "Unknown action" })).setMimeType(ContentService.MimeType.JSON);
  } catch (err) {
    return ContentService.createTextOutput(JSON.stringify({ success: false, error: err.toString() })).setMimeType(ContentService.MimeType.JSON);
  }
}

/**
 * Trigger: whenever a collaborator edits any shot cell, update the 'Last Modified' timestamp in B3.
 */
function onEdit(e) {
  var sheet = e.source.getActiveSheet();
  var row = e.range.getRow();
  if (row >= 6) {
    var nowStr = Utilities.formatDate(new Date(), "GMT", "yyyy-MM-dd HH:mm:ss");
    sheet.getRange(3, 2).setValue(nowStr);
  }
}

function colToLetter(colIdx) {
  var letter = "";
  var temp = colIdx;
  while (temp > 0) {
    var rem = (temp - 1) % 26;
    letter = String.fromCharCode(65 + rem) + letter;
    temp = Math.floor((temp - 1) / 26);
  }
  return letter || "A";
}

function contrastTextColor(hexColor) {
  var clean = (hexColor || "").replace("#", "").trim();
  if (clean.length === 3) {
    clean = clean[0] + clean[0] + clean[1] + clean[1] + clean[2] + clean[2];
  }
  if (clean.length !== 6) {
    return "#ffffff";
  }
  var r = parseInt(clean.substring(0, 2), 16);
  var g = parseInt(clean.substring(2, 4), 16);
  var b = parseInt(clean.substring(4, 6), 16);
  if (isNaN(r) || isNaN(g) || isNaN(b)) {
    return "#ffffff";
  }
  var lum = 0.299 * r + 0.587 * g + 0.114 * b;
  return lum > 165 ? "#1f2328" : "#ffffff";
}

function normalizeCheckboxValue(val) {
  if (val === true || val === false) return val;
  var s = (val !== null && val !== undefined ? val.toString().trim().toLowerCase() : "");
  return s === "true" || s === "1" || s === "yes" || s === "checked";
}

function getOrCreateThumbnailsFolder(projectName) {
  var folderName = "VFX_Thumbnails_" + (projectName || "Project");
  var folders = DriveApp.getFoldersByName(folderName);
  var folder = null;
  if (folders.hasNext()) {
    folder = folders.next();
  } else {
    folder = DriveApp.createFolder(folderName);
  }
  try {
    folder.setSharing(DriveApp.Access.ANYONE_WITH_LINK, DriveApp.Permission.VIEW);
  } catch (e) {
    Logger.log("Sharing permission warning: " + e);
  }
  return folder;
}

/**
 * Build a single-pass map of filename -> [File, ...] in the thumbnails folder
 * to avoid per-shot DriveApp.getFilesByName() RPC calls.
 */
function indexThumbFolder(folder) {
  var map = {};
  var files = folder.getFiles();
  while (files.hasNext()) {
    var f = files.next();
    var fname = f.getName();
    if (!map[fname]) {
      map[fname] = [];
    }
    map[fname].push(f);
  }
  return map;
}

/**
 * Reuse an existing Drive thumbnail if its stored hash matches, or upload a new file.
 */
function upsertThumbnailFile(thumbFolder, existingMap, shotId, thumbB64, thumbHash) {
  var fileName = (shotId || "shot") + ".png";
  var existingList = existingMap[fileName] || [];

  if (existingList.length === 1 && thumbHash) {
    try {
      if (existingList[0].getDescription() === thumbHash) {
        return { fileId: existingList[0].getId(), reused: true };
      }
    } catch (descErr) {
      Logger.log("Description check warning for " + fileName + ": " + descErr);
    }
  }

  for (var i = 0; i < existingList.length; i++) {
    try {
      existingList[i].setTrashed(true);
    } catch (trashErr) {}
  }

  var decoded = Utilities.base64Decode(thumbB64);
  var blob = Utilities.newBlob(decoded, "image/png", fileName);
  var file = thumbFolder.createFile(blob);
  if (thumbHash) {
    try {
      file.setDescription(thumbHash);
    } catch (setDescErr) {}
  }
  existingMap[fileName] = [file];
  return { fileId: file.getId(), reused: false };
}

function readMetadata(sheet) {
  var lastRow = sheet.getLastRow();
  if (lastRow < 3) {
    return {
      success: true,
      script_version: SCRIPT_VERSION,
      last_modified: "",
      total_shots: 0,
      summary: {}
    };
  }

  var vals = sheet.getRange(3, 1, 1, 8).getValues()[0];
  var project = vals[0] !== null && vals[0] !== undefined ? vals[0].toString() : "";
  var lastModified = "";
  if (vals[1] instanceof Date) {
    lastModified = Utilities.formatDate(vals[1], Session.getScriptTimeZone(), "yyyy-MM-dd HH:mm:ss");
  } else if (vals[1] !== null && vals[1] !== undefined) {
    lastModified = vals[1].toString().trim();
  }
  var totalShots = parseInt(vals[2], 10) || 0;
  var approved = parseInt(vals[3], 10) || 0;
  var wip = parseInt(vals[4], 10) || 0;
  var review = parseInt(vals[5], 10) || 0;
  var pending = parseInt(vals[6], 10) || 0;
  var omit = parseInt(vals[7], 10) || 0;

  return {
    success: true,
    script_version: SCRIPT_VERSION,
    project: project,
    last_modified: lastModified,
    total_shots: totalShots,
    summary: {
      total: totalShots,
      approved: approved,
      wip: wip,
      review: review,
      pending: pending,
      omit: omit
    }
  };
}

function readAllShots(sheet) {
  var lastRow = sheet.getLastRow();
  var meta = readMetadata(sheet);
  if (lastRow < 6) {
    return {
      success: true,
      script_version: SCRIPT_VERSION,
      last_modified: meta.last_modified,
      project: meta.project,
      summary: meta.summary,
      shots: []
    };
  }

  var headers = sheet.getRange(5, 1, 1, sheet.getLastColumn()).getValues()[0];
  var data = sheet.getRange(6, 1, lastRow - 5, headers.length).getValues();
  var shots = [];

  for (var r = 0; r < data.length; r++) {
    var row = data[r];
    var shotObj = {};
    var customFields = {};
    for (var c = 0; c < headers.length; c++) {
      var hName = headers[c] !== null && headers[c] !== undefined ? headers[c].toString().trim() : "";
      if (!hName) continue;
      var rawVal = row[c];
      var strVal = "";
      if (rawVal === true || rawVal === false) {
        strVal = rawVal ? "True" : "False";
      } else if (rawVal instanceof Date) {
        strVal = Utilities.formatDate(rawVal, Session.getScriptTimeZone(), "yyyy-MM-dd");
      } else if (rawVal !== null && rawVal !== undefined) {
        strVal = rawVal.toString().trim();
      }
      shotObj[hName] = strVal;
      if (!BUILTIN_HEADERS[hName]) {
        customFields[hName] = strVal;
      }
    }
    if (shotObj["Shot ID"] || shotObj["Clip Name"]) {
      shotObj["shot_id"] = shotObj["Shot ID"] || "";
      shotObj["name"] = shotObj["Clip Name"] || "";
      shotObj["duration"] = shotObj["Duration"] || "";
      shotObj["fps"] = shotObj["FPS"] || "";
      shotObj["start_tc"] = shotObj["Start TC"] || "";
      shotObj["end_tc"] = shotObj["End TC"] || "";
      shotObj["status"] = shotObj["Status"] || "Pending";
      shotObj["assign"] = shotObj["Assign"] || "";
      shotObj["difficulty"] = shotObj["Difficulty"] || "";
      shotObj["prior"] = shotObj["Prior"] || "";
      shotObj["notes"] = shotObj["Notes"] || "";
      shotObj["timeline"] = shotObj["Timeline"] || "";
      shotObj["handles"] = shotObj["Handles"] || "10";
      shotObj["custom_fields"] = customFields;
      shots.push(shotObj);
    }
  }

  return {
    success: true,
    script_version: SCRIPT_VERSION,
    last_modified: meta.last_modified,
    project: meta.project,
    summary: meta.summary,
    shots: shots
  };
}

/**
 * Cleanly remove existing filter, row bandings, data validations, and conditional rules before rewriting.
 */
function resetSheetStructure(sheet) {
  try {
    var existingFilter = sheet.getFilter();
    if (existingFilter) {
      existingFilter.remove();
    }
  } catch (e) {}

  try {
    var bandings = sheet.getBandings();
    for (var b = 0; b < bandings.length; b++) {
      bandings[b].remove();
    }
  } catch (e) {}

  try {
    sheet.setConditionalFormatRules([]);
  } catch (e) {}

  try {
    var maxRows = sheet.getMaxRows();
    var maxCols = sheet.getMaxColumns();
    if (maxRows > 0 && maxCols > 0) {
      sheet.getRange(1, 1, maxRows, maxCols).clearDataValidations();
    }
  } catch (e) {}

  sheet.clear();
}

function applyInteractiveTableFeatures(sheet, headers, shotCount, columnSchema) {
  if (shotCount <= 0 || !headers.length) return;

  var tableRange = sheet.getRange(5, 1, shotCount + 1, headers.length);

  // 1. Alternating row banding & clean table grid borders
  try {
    var banding = tableRange.applyRowBanding(SpreadsheetApp.BandingTheme.LIGHT_GREY, true, false);
    banding
      .setHeaderRowColor("#282c34")
      .setFirstRowColor("#ffffff")
      .setSecondRowColor("#f6f8fa");
  } catch (bandErr) {
    Logger.log("Banding warning: " + bandErr);
  }
  tableRange.setBorder(true, true, true, true, true, true, "#d0d7de", SpreadsheetApp.BorderStyle.SOLID);

  // 2. Column filter & sort dropdowns on the header row (Row 5)
  try {
    tableRange.createFilter();
  } catch (filterErr) {
    Logger.log("Filter warning: " + filterErr);
  }

  // 3. Column widths for clean table readability
  var widthDefaults = {
    "Shot ID": 115,
    "Clip Name": 185,
    "Thumbnails": 140,
    "Duration": 85,
    "FPS": 70,
    "Handles": 80,
    "Start TC": 105,
    "End TC": 105,
    "Status": 130,
    "Assign": 145,
    "Notes": 260
  };

  var schema = columnSchema || {};
  if (!schema["Status"]) {
    schema["Status"] = { type: "status", options: DEFAULT_STATUS_OPTIONS, allow_invalid: true };
  }

  // 4. Dropdown validations, checkboxes, and dynamic conditional formatting rules
  var cfRules = [];
  for (var h = 0; h < headers.length; h++) {
    var colName = headers[h];
    var colIdx = h + 1;
    var spec = schema[colName] || null;

    if (widthDefaults[colName]) {
      sheet.setColumnWidth(colIdx, widthDefaults[colName]);
    } else if (spec) {
      sheet.setColumnWidth(colIdx, spec.type === "checkbox" ? 90 : 130);
    }

    if (!spec) continue;

    var colRange = sheet.getRange(6, colIdx, shotCount, 1);

    if (spec.type === "checkbox") {
      var cbRule = SpreadsheetApp.newDataValidation().requireCheckbox().build();
      colRange.setDataValidation(cbRule);
      colRange.setHorizontalAlignment("center");
      continue;
    }

    var options = spec.options || [];
    if (options.length > 0) {
      var optNames = [];
      for (var o = 0; o < options.length; o++) {
        var optName = options[o] && options[o].name ? options[o].name.toString().trim() : "";
        if (optName) {
          optNames.push(optName);
        }
      }

      if (optNames.length > 0) {
        var dvRule = SpreadsheetApp.newDataValidation()
          .requireValueInList(optNames, true)
          .setAllowInvalid(spec.allow_invalid !== false)
          .build();
        colRange.setDataValidation(dvRule);
      }

      // Apply live conditional formatting badges for Status & Select columns
      if (spec.type === "status" || spec.type === "select" || spec.type === "people") {
        if (spec.type === "status" || spec.type === "select") {
          colRange.setHorizontalAlignment("center");
        }
        for (var k = 0; k < options.length; k++) {
          var opt = options[k];
          if (!opt || !opt.name || !opt.color) continue;
          var fg = contrastTextColor(opt.color);
          var rule = SpreadsheetApp.newConditionalFormatRule()
            .whenTextEqualTo(opt.name)
            .setBackground(opt.color)
            .setFontColor(fg)
            .setBold(true)
            .setRanges([colRange])
            .build();
          cfRules.push(rule);
        }
      }
    }
  }

  if (cfRules.length > 0) {
    sheet.setConditionalFormatRules(cfRules);
  }
}

/**
 * Snapshot existing Shot ID -> thumbnail formula pairs from rows 6+ before clearing the sheet,
 * so Data-Only pushes preserve existing =IMAGE(...) thumbnails without Drive API calls.
 */
function readExistingThumbFormulas(sheet) {
  var map = {};
  var lastRow = sheet.getLastRow();
  var lastCol = sheet.getLastColumn();
  if (lastRow < 6 || lastCol < 1) {
    return map;
  }

  var headers = sheet.getRange(5, 1, 1, lastCol).getValues()[0];
  var shotColIdx = headers.indexOf("Shot ID") + 1;
  var thumbColIdx = headers.indexOf("Thumbnails") + 1;
  if (shotColIdx < 1 || thumbColIdx < 1) {
    return map;
  }

  var rowCount = lastRow - 5;
  var shotVals = sheet.getRange(6, shotColIdx, rowCount, 1).getValues();
  var thumbFormulas = sheet.getRange(6, thumbColIdx, rowCount, 1).getFormulas();
  for (var i = 0; i < rowCount; i++) {
    var sid = shotVals[i][0] !== null && shotVals[i][0] !== undefined ? shotVals[i][0].toString().trim() : "";
    var formula = thumbFormulas[i][0] ? thumbFormulas[i][0].toString().trim() : "";
    if (sid && formula) {
      map[sid] = formula;
    }
  }
  return map;
}

function writeShotsAndDashboard(sheet, payload) {
  var deferThumbs = !!payload.defer_thumbnails;
  var preserveThumbs = !!payload.preserve_thumbnails && !deferThumbs;
  var preservedThumbs = preserveThumbs ? readExistingThumbFormulas(sheet) : {};

  resetSheetStructure(sheet);

  var project = payload.project_name || "VFX Project";
  var lastModified = payload.last_modified || Utilities.formatDate(new Date(), "GMT", "yyyy-MM-dd HH:mm:ss");
  var sum = payload.summary || {};
  var headers = payload.headers || [
    "Shot ID", "Clip Name", "Thumbnails", "Duration", "FPS", "Handles",
    "Start TC", "End TC", "Status", "Assign", "Notes"
  ];
  var shots = payload.shots || [];
  var columnSchema = payload.column_schema || {};

  // Row 1: Title
  var titleRange = sheet.getRange(1, 1, 1, Math.max(8, headers.length));
  titleRange.merge();
  titleRange.setValue("VFX SHOT BREAKDOWN & DASHBOARD - " + project.toUpperCase());
  titleRange.setBackground("#1e2227").setFontColor("#ffffff").setFontWeight("bold").setFontSize(13).setHorizontalAlignment("center");
  sheet.setRowHeight(1, 32);

  // Row 2: KPI Headers
  var kpiHeaders = ["Project", "Last Modified", "Total Shots", "Approved", "WIP", "Review", "Pending", "Omit"];
  var kpiHeaderRange = sheet.getRange(2, 1, 1, 8);
  kpiHeaderRange.setValues([kpiHeaders]);
  kpiHeaderRange.setBackground("#2c313a").setFontColor("#abb2bf").setFontWeight("bold").setFontSize(10).setHorizontalAlignment("center");
  sheet.setRowHeight(2, 22);

  // Row 3: KPI Values (live formulas when shots exist so edits in sheet update KPIs immediately)
  var statusColIdx = headers.indexOf("Status") + 1;
  var shotIdColIdx = headers.indexOf("Shot ID") + 1;
  var kpiValues;
  if (shots.length > 0 && statusColIdx > 0 && shotIdColIdx > 0) {
    var lastDataRow = 5 + shots.length;
    var idCol = colToLetter(shotIdColIdx);
    var stCol = colToLetter(statusColIdx);
    var stRangeStr = stCol + "6:" + stCol + lastDataRow;
    kpiValues = [
      project,
      lastModified,
      "=COUNTA(" + idCol + "6:" + idCol + lastDataRow + ")",
      '=COUNTIF(' + stRangeStr + ', "*Appr*")',
      '=COUNTIF(' + stRangeStr + ', "*WIP*")',
      '=COUNTIF(' + stRangeStr + ', "*Rev*")',
      "=MAX(0, C3 - D3 - E3 - F3 - H3)",
      '=COUNTIF(' + stRangeStr + ', "*Omit*")'
    ];
  } else {
    kpiValues = [
      project,
      lastModified,
      shots.length,
      sum.approved || 0,
      sum.wip || 0,
      sum.review || 0,
      sum.pending || 0,
      sum.omit || 0
    ];
  }
  var kpiValueRange = sheet.getRange(3, 1, 1, 8);
  sheet.getRange(3, 2).setNumberFormat("@");
  kpiValueRange.setValues([kpiValues]);
  kpiValueRange.setFontWeight("bold").setFontSize(11).setHorizontalAlignment("center");
  kpiValueRange.setBackgrounds([["#3b4048", "#3b4048", "#21252b", "#1e3a29", "#3d2f1d", "#1c3247", "#282c34", "#3d1f24"]]);
  kpiValueRange.setFontColors([["#ffffff", "#61afef", "#ffffff", "#98c379", "#e5c07b", "#61afef", "#abb2bf", "#e06c75"]]);
  sheet.setRowHeight(3, 26);

  // Row 4: Blank spacer
  sheet.setRowHeight(4, 12);

  // Row 5: Master Table Headers
  var thRange = sheet.getRange(5, 1, 1, headers.length);
  thRange.setValues([headers]);
  thRange.setBackground("#282c34").setFontColor("#61afef").setFontWeight("bold").setFontSize(10).setVerticalAlignment("middle");
  sheet.setRowHeight(5, 28);

  // Freeze rows up to header (Row 5)
  sheet.setFrozenRows(5);

  var thumbFolder = null;
  var existingMap = null;
  var driveErrorMsg = null;
  var thumbCount = 0;
  var reusedCount = 0;
  var preservedCount = 0;
  var hasInlineThumbs = !deferThumbs && shots.some(function(s) { return !!s.thumb_b64; });
  var expectThumbs = hasInlineThumbs || !!payload.has_thumbnails;

  if (hasInlineThumbs) {
    try {
      thumbFolder = getOrCreateThumbnailsFolder(project);
      existingMap = indexThumbFolder(thumbFolder);
    } catch (driveErr) {
      driveErrorMsg = driveErr.toString();
      Logger.log("Drive folder initialization error: " + driveErr);
    }
  }

  // Row 6+: Shot Rows
  if (shots.length > 0) {
    var rowData = [];
    for (var i = 0; i < shots.length; i++) {
      var s = shots[i];
      var row = [];
      for (var h = 0; h < headers.length; h++) {
        var colName = headers[h];
        var colSpec = columnSchema[colName];
        if (colName === "Shot ID") row.push(s.shot_id || "");
        else if (colName === "Clip Name") row.push(s.name || "");
        else if (colName === "Thumbnails") row.push("");
        else if (colName === "Duration") row.push(s.duration || "");
        else if (colName === "FPS") row.push(s.fps !== undefined && s.fps !== null && s.fps !== "" && s.fps !== 0 ? s.fps : (s["FPS"] || ""));
        else if (colName === "Handles") row.push(s.handles || "");
        else if (colName === "Start TC") row.push(s.start_tc || "");
        else if (colName === "End TC") row.push(s.end_tc || "");
        else if (colName === "Status") row.push(s.status || "Pending");
        else if (colName === "Assign") row.push(s.assign || "");
        else if (colName === "Difficulty") row.push(s["Difficulty"] !== undefined ? s["Difficulty"] : (s.difficulty || ""));
        else if (colName === "Prior") row.push(s["Prior"] !== undefined ? s["Prior"] : (s.prior || ""));
        else if (colName === "Notes") row.push(s.notes || "");
        else if (colName === "Timeline") row.push(s["Timeline"] !== undefined ? s["Timeline"] : (s.timeline || ""));
        else if (colSpec && colSpec.type === "checkbox") row.push(normalizeCheckboxValue(s[colName]));
        else row.push(s[colName] || "");
      }
      rowData.push(row);
    }

    var dataRange = sheet.getRange(6, 1, rowData.length, headers.length);
    dataRange.setValues(rowData);
    dataRange.setFontSize(10).setVerticalAlignment("middle");

    // Apply interactive table features (banding, filter, dropdowns, checkboxes, conditional formatting)
    applyInteractiveTableFeatures(sheet, headers, shots.length, columnSchema);

    // Restore preserved thumbnail formulas when performing a Data-Only push
    var thumbColIdx = headers.indexOf("Thumbnails") + 1;
    if (preserveThumbs && !hasInlineThumbs && !deferThumbs && thumbColIdx > 0) {
      var preservedCol = [];
      for (var p = 0; p < shots.length; p++) {
        var psid = shots[p].shot_id !== null && shots[p].shot_id !== undefined
          ? shots[p].shot_id.toString().trim()
          : "";
        var pf = psid ? (preservedThumbs[psid] || "") : "";
        if (pf) {
          preservedCol.push([pf]);
          preservedCount++;
        } else {
          preservedCol.push([""]);
        }
      }
      if (preservedCount > 0) {
        sheet.getRange(6, thumbColIdx, shots.length, 1).setFormulas(preservedCol);
      }
    }

    // Batched row heights
    if (expectThumbs || preservedCount > 0) {
      sheet.setRowHeights(6, shots.length, 54);
    } else {
      sheet.setRowHeights(6, shots.length, 28);
    }

    // Inline thumbnail processing (only when not deferred to push_thumbs batches)
    if (hasInlineThumbs && thumbFolder && thumbColIdx > 0) {
      var formulaCol = [];
      var anyFormula = false;
      for (var t = 0; t < shots.length; t++) {
        var sh = shots[t];
        if (sh.thumb_b64) {
          try {
            var up = upsertThumbnailFile(thumbFolder, existingMap, sh.shot_id, sh.thumb_b64, sh.thumb_hash || "");
            var imgUrl = "https://drive.google.com/thumbnail?id=" + up.fileId + "&sz=w300";
            formulaCol.push(['=IMAGE("' + imgUrl + '")']);
            anyFormula = true;
            if (up.reused) {
              reusedCount++;
            } else {
              thumbCount++;
            }
          } catch (imgErr) {
            Logger.log("Thumbnail error for " + sh.shot_id + ": " + imgErr);
            formulaCol.push([""]);
          }
        } else {
          formulaCol.push([""]);
        }
      }
      if (anyFormula) {
        sheet.getRange(6, thumbColIdx, shots.length, 1).setFormulas(formulaCol);
      }
    }
  }

  return {
    thumbCount: thumbCount,
    reusedCount: reusedCount,
    preservedCount: preservedCount,
    driveError: driveErrorMsg
  };
}

/**
 * Chunked thumbnail uploader: uploads/reuses a batch of thumbnails in Google Drive
 * and writes their =IMAGE() formulas into the matching shot rows.
 */
function writeThumbnailBatch(sheet, payload) {
  var project = payload.project_name || "VFX Project";
  var thumbs = payload.thumbs || [];
  if (!thumbs.length) {
    return { thumbCount: 0, reusedCount: 0, driveError: null };
  }

  var lastRow = sheet.getLastRow();
  var lastCol = sheet.getLastColumn();
  if (lastRow < 6 || lastCol < 1) {
    return { thumbCount: 0, reusedCount: 0, driveError: null };
  }

  var headers = sheet.getRange(5, 1, 1, lastCol).getValues()[0];
  var shotColIdx = headers.indexOf("Shot ID") + 1;
  var thumbColIdx = headers.indexOf("Thumbnails") + 1;
  if (shotColIdx < 1 || thumbColIdx < 1) {
    return { thumbCount: 0, reusedCount: 0, driveError: null };
  }

  var shotVals = sheet.getRange(6, shotColIdx, lastRow - 5, 1).getValues();
  var shotRowMap = {};
  for (var i = 0; i < shotVals.length; i++) {
    var sid = shotVals[i][0] !== null && shotVals[i][0] !== undefined ? shotVals[i][0].toString().trim() : "";
    if (sid) {
      shotRowMap[sid] = 6 + i;
    }
  }

  var thumbFolder = null;
  var existingMap = null;
  try {
    thumbFolder = getOrCreateThumbnailsFolder(project);
    existingMap = indexThumbFolder(thumbFolder);
  } catch (driveErr) {
    return { thumbCount: 0, reusedCount: 0, driveError: driveErr.toString() };
  }

  var thumbCount = 0;
  var reusedCount = 0;
  var rowUpdates = [];

  for (var j = 0; j < thumbs.length; j++) {
    var item = thumbs[j];
    if (!item || !item.shot_id || !item.thumb_b64) continue;
    var rowNum = shotRowMap[item.shot_id];
    if (!rowNum) continue;
    try {
      var up = upsertThumbnailFile(thumbFolder, existingMap, item.shot_id, item.thumb_b64, item.thumb_hash || "");
      var imgUrl = "https://drive.google.com/thumbnail?id=" + up.fileId + "&sz=w300";
      rowUpdates.push({ row: rowNum, formula: '=IMAGE("' + imgUrl + '")' });
      if (up.reused) {
        reusedCount++;
      } else {
        thumbCount++;
      }
    } catch (imgErr) {
      Logger.log("Batch thumbnail error for " + item.shot_id + ": " + imgErr);
    }
  }

  if (rowUpdates.length > 0) {
    rowUpdates.sort(function(a, b) { return a.row - b.row; });
    var contiguous = true;
    for (var k = 1; k < rowUpdates.length; k++) {
      if (rowUpdates[k].row !== rowUpdates[k - 1].row + 1) {
        contiguous = false;
        break;
      }
    }
    if (contiguous) {
      var formulas = rowUpdates.map(function(u) { return [u.formula]; });
      sheet.getRange(rowUpdates[0].row, thumbColIdx, rowUpdates.length, 1).setFormulas(formulas);
    } else {
      for (var m = 0; m < rowUpdates.length; m++) {
        sheet.getRange(rowUpdates[m].row, thumbColIdx).setFormula(rowUpdates[m].formula);
      }
    }
  }

  return {
    thumbCount: thumbCount,
    reusedCount: reusedCount,
    driveError: null
  };
}
