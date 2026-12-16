const childProcess = require("node:child_process");

const originalExec = childProcess.exec;
const NET_USE = /^net\s+use\s*$/i;

childProcess.exec = function exec(command, options, callback) {
  if (typeof command === "string" && NET_USE.test(command.trim())) {
    const done = typeof options === "function" ? options : callback;
    const child = {
      pid: -1,
      stdout: null,
      stderr: null,
      on() {
        return child;
      },
      once() {
        return child;
      },
      kill() {
        return true;
      },
    };
    if (typeof done === "function") process.nextTick(done, null, "", "");
    return child;
  }
  return originalExec.apply(this, arguments);
};
