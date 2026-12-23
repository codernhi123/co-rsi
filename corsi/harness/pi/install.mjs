// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { createHash } from 'node:crypto';
import { readFile, writeFile } from 'node:fs/promises';

const identity = JSON.parse(await readFile(new URL('./upstream.json', import.meta.url)));
const base = 'https://raw.githubusercontent.com/earendil-works/pi/' + identity.commit
  + '/packages/coding-agent/install-lock/';
const files = {};
for (const [name, sha256] of Object.entries(identity.install_files)) {
  const response = await fetch(base + name, { signal: AbortSignal.timeout(60000) });
  if (!response.ok) throw new Error(`Pi install manifest HTTP ${response.status}`);
  const data = Buffer.from(await response.arrayBuffer());
  if (createHash('sha256').update(data).digest('hex') !== sha256) {
    throw new Error(`Pi install manifest hash mismatch: ${name}`);
  }
  files[name] = data;
}
const lock = JSON.parse(files['package-lock.json']);
for (const [name, integrity] of Object.entries(identity.npm_integrity)) {
  const locked = lock.packages['node_modules/' + name];
  if (!locked || locked.version !== identity.version
      || (locked.integrity && locked.integrity !== integrity)) {
    throw new Error(`Pi npm package differs from official locked release: ${name}`);
  }
  locked.integrity = integrity;
}
for (const [name, data] of Object.entries(files)) {
  await writeFile(name, name === 'package-lock.json' ? JSON.stringify(lock) : data);
}
