const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { parseInstallLink } = require("../install-link");
const checkResources = require("../build/check-resources");

test("parseInstallLink rejects credentials, ports, and control characters", () => {
  assert.deepEqual(
    parseInstallLink("frame-control://install?url=https://example.com/app.apk"),
    { kind: "url", target: "https://example.com/app.apk" }
  );
  for (const bad of [
    "frame-control://user:pass@install?url=https://example.com/app.apk",
    "frame-control://install:8080?url=https://example.com/app.apk",
    "frame-control://install?url=https://example.com/app.apk%0Aevil",
    "frame-control://install?url=https://example.com/app.apk%0Devil",
    "frame-control://install?url=https://example.com/app.apk%09tab",
    "frame-control://install?url=https://example.com/app.apk\n",
  ]) {
    assert.equal(parseInstallLink(bad), null, `expected rejection for ${JSON.stringify(bad)}`);
  }
});

test("check-resources treats directories at required file paths as missing", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "frame-res-test-"));
  try {
    const dirAtFile = path.join(root, checkResources.REQUIRED[0]);
    fs.mkdirSync(dirAtFile, { recursive: true });
    assert.ok(checkResources.missing(root).includes(checkResources.REQUIRED[0]));
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("check-resources requires headset wrapper, backup private helper, importer, and rejects symlinks", () => {
  for (const name of ["ui/local-bin/ssh", "ui/frame_existing.py", "ui/frame_backup_private.py"]) {
    assert.ok(checkResources.REQUIRED.includes(name), `missing ${name}`);
  }
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "frame-res-test-"));
  const outside = path.join(root, "outside");
  const target = path.join(root, "target");
  try {
    for (const name of checkResources.REQUIRED) {
      const file = path.join(target, name);
      fs.mkdirSync(path.dirname(file), { recursive: true });
      fs.writeFileSync(file, "x");
    }
    assert.deepEqual(checkResources.missing(target), []);
    if (process.platform !== "win32") {
      const wrapper = path.join(target, "ui/local-bin/ssh");
      fs.unlinkSync(wrapper);
      fs.writeFileSync(outside, "x");
      fs.symlinkSync(outside, wrapper);
      assert.ok(checkResources.missing(target).includes("ui/local-bin/ssh"));
    }
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("afterPack rejects every missing or empty Framey asset", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "frame-res-framey-"));
  const resources = path.join(root, "resources");
  const required = [
    "ui/framey_compatibility.py",
    "ui/framey-compatibility.json",
    "ui/vendor/emuchievements-2.0.5/aarch64.gz",
    "ui/vendor/emuchievements-2.0.5/x86_64.gz",
    "ui/vendor/emuchievements-2.0.5/main.py.gz",
    "ui/vendor/emuchievements-2.0.5/source.tar.gz",
    "ui/vendor/emuchievements-2.0.5/LICENSE.txt",
    "ui/vendor/emuchievements-2.0.5/README.md",
    "scripts/build-framey-emuchievements.py",
    "ui/vendor/wine-cellar-0.2.1/aarch64.gz",
    "ui/vendor/wine-cellar-0.2.1/main.py.gz",
    "ui/vendor/wine-cellar-0.2.1/main.py",
    "ui/vendor/wine-cellar-0.2.1/LICENSE.txt",
    "ui/vendor/wine-cellar-0.2.1/README.md",
  ];
  const context = { electronPlatformName: "linux", appOutDir: root };
  try {
    for (const name of checkResources.REQUIRED) {
      const file = path.join(resources, name);
      fs.mkdirSync(path.dirname(file), { recursive: true });
      fs.writeFileSync(file, "x");
    }
    await checkResources.default(context);
    for (const name of required) {
      const file = path.join(resources, name);
      fs.unlinkSync(file);
      await assert.rejects(checkResources.default(context), (error) => error.message.includes(name));
      fs.writeFileSync(file, "");
      await assert.rejects(checkResources.default(context), (error) => error.message.includes(name));
      fs.writeFileSync(file, "x");
    }
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});
