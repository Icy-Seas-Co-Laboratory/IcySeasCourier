const { spawnSync } = require('node:child_process');
const { copyFileSync, mkdtempSync, rmSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { basename, join, resolve } = require('node:path');

const input = resolve(process.argv[2]);
const toolDirectory = process.env.COURIER_CODESIGNTOOL;
const captureInput = process.env.WINDOWS_SIGN_CAPTURE_INPUT;
const output = mkdtempSync(join(tmpdir(), 'courier-signed-'));
try {
  const result = spawnSync('java', [
    '-jar', join(toolDirectory, 'jar', 'code_sign_tool-1.3.3.jar'), 'sign',
    `-username=${process.env.ESIGNER_USERNAME}`,
    `-password=${process.env.ESIGNER_PASSWORD}`,
    `-totp_secret=${process.env.ESIGNER_TOTP_SECRET}`,
    `-input_file_path=${input}`,
    `-output_dir_path=${output}`,
  ], { cwd: toolDirectory, timeout: 120_000, stdio: 'pipe' });
  if (result.error) {
    throw new Error(`Could not run SSL.com CodeSignTool (${result.error.code}).`);
  }
  if (result.status !== 0) {
    throw new Error(`SSL.com CodeSignTool exited with status ${result.status}.`);
  }
  copyFileSync(join(output, basename(input)), input);
  // Tauri restores the unsigned main executable after building the installer.
  // Consumers that compare the installed executable can retain the exact signed copy.
  if (captureInput && resolve(captureInput).toLowerCase() === input.toLowerCase()) {
    copyFileSync(input, process.env.WINDOWS_SIGN_CAPTURE_OUTPUT);
  }
  console.log(`Signed ${basename(input)} with SSL.com CodeSignTool.`);
} finally {
  rmSync(output, { recursive: true, force: true });
}
