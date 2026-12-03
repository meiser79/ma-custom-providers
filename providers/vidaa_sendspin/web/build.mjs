import * as esbuild from 'esbuild';
import { cp, mkdir, readdir, readFile, rm, writeFile } from 'node:fs/promises';

// Unique per build: shown in the debug log and appended to the script URL so
// TV browsers never pair a fresh index.html with a cached sendspin.js.
const buildId = new Date().toISOString().replace(/\D/g, '').slice(0, 14);

// Built straight into the Music Assistant plugin, which serves it itself. Checked
// in, since Music Assistant installs the plugin without running npm.
const out = '../www';

await rm(out, { recursive: true, force: true });
await mkdir(out, { recursive: true });

await esbuild.build({
  entryPoints: ['src/main.js'],
  bundle: true,
  outfile: `${out}/sendspin.js`,
  format: 'iife',
  target: ['es2017'],
  platform: 'browser',
  sourcemap: false,
  minify: false,
  define: {
    'process.env.NODE_ENV': '"production"',
    __BUILD_ID__: JSON.stringify(buildId)
  }
});

await cp('public', out, { recursive: true });

// Bundle the Inter font so the TV needs no internet access.
await mkdir(`${out}/fonts`, { recursive: true });
for (const weight of [400, 600, 700]) {
  for (const ext of ['woff2', 'woff']) {
    const file = `inter-latin-${weight}-normal.${ext}`;
    await cp(`node_modules/@fontsource/inter/files/${file}`, `${out}/fonts/${file}`);
  }
}

// Ship the licence texts of everything bundled into sendspin.js (the runtime dependencies,
// followed recursively) and of the Inter font, as their licences require.
async function packageLicense(name) {
  const dir = `node_modules/${name}`;
  const pkg = JSON.parse(await readFile(`${dir}/package.json`, 'utf8'));
  const files = (await readdir(dir)).filter((f) => /^(licen[cs]e|notice|copying)/i.test(f)).sort();
  if (!files.length) throw new Error(`${name} has no licence file`);
  const texts = await Promise.all(files.map((f) => readFile(`${dir}/${f}`, 'utf8')));
  return { pkg, text: texts.map((t) => t.trim()).join('\n\n') };
}

const seen = new Set();
const licences = [];
async function addWithDependencies(name) {
  if (seen.has(name)) return;
  seen.add(name);
  const { pkg, text } = await packageLicense(name);
  licences.push({ pkg, text });
  for (const dep of Object.keys(pkg.dependencies ?? {}).sort()) await addWithDependencies(dep);
}
const ownPackage = JSON.parse(await readFile('package.json', 'utf8'));
for (const dep of Object.keys(ownPackage.dependencies ?? {}).sort()) await addWithDependencies(dep);
licences.push(await packageLicense('@fontsource/inter'));

const rule = '='.repeat(78);
await writeFile(
  `${out}/THIRD_PARTY_LICENSES.txt`,
  'Third-party software bundled into sendspin.js, and the Inter font in fonts/.\n\n' +
    licences
      .map(({ pkg, text }) => `${rule}\n${pkg.name} ${pkg.version} (${pkg.license})\n${rule}\n\n${text}\n`)
      .join('\n')
);

const html = await readFile(`${out}/index.html`, 'utf8');
await writeFile(`${out}/index.html`, html.replace('src="sendspin.js"', `src="sendspin.js?v=${buildId}"`));

console.log(`Built ${out}/ (build ${buildId})`);
