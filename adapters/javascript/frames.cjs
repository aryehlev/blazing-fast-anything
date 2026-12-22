// Loaded before a program that is profiled a second time: functions are no longer inlined into their callers, so each has
// stack frames of its own (see bfa_js_profile.py).
const v8 = require("v8");
v8.setFlagsFromString("--no-turbo-inlining");
if (parseInt(process.versions.v8) >= 12) v8.setFlagsFromString("--no-maglev-inlining");
