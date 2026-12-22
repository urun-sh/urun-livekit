// Bundles the media tap and its dependencies into the one file the Python
// package ships, with the license of every bundled package next to it.
import { existsSync, readdirSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { build } from 'esbuild'

const out = '../src/urun_livekit/realita/tap.bundle'

const { metafile } = await build({
  entryPoints: ['tap.mjs'],
  outfile: `${out}.mjs`,
  bundle: true,
  platform: 'node',
  format: 'esm',
  target: 'node22',
  metafile: true,
  // CommonJS dependencies call require() for Node's built-in modules.
  banner: {
    js: "import { createRequire } from 'node:module'\nconst require = createRequire(import.meta.url)",
  },
  logLevel: 'warning',
})

// A bundled file belongs to the deepest directory above it that names a package.
function packageOf(file) {
  for (let dir = dirname(file); dir.includes('node_modules'); dir = dirname(dir)) {
    const manifest = join(dir, 'package.json')
    if (existsSync(manifest) && JSON.parse(readFileSync(manifest, 'utf8')).version) return dir
  }
}
const packages = new Set(Object.keys(metafile.inputs).map(packageOf).filter(Boolean))

// The package's license files; without one, its README's license section, or
// failing that the author its manifest names.
function licenseTexts(dir, author) {
  const names = readdirSync(dir).sort()
  const read = (file) => readFileSync(join(dir, file), 'utf8').trim()
  const files = names.filter((file) => /^(licen[cs]e|copying|notice)/i.test(file)).map(read)
  if (files.length) return files
  const readme = names.find((file) => /^readme/i.test(file))
  const section = readme && read(readme).match(/^#+ *licen[cs]e[\s\S]*/im)?.[0]
  if (section) return [section]
  return author ? [`Author: ${author.name ?? author}`] : []
}

const notices = [...packages].sort().map((dir) => {
  const manifest = JSON.parse(readFileSync(join(dir, 'package.json'), 'utf8'))
  const { name, version, license, author } = manifest
  const title = `${name} ${version} (${license ?? 'see the text below'})`
  return [title, ...licenseTexts(dir, author)].join('\n\n')
})

writeFileSync(
  `${out}.LICENSES.txt`,
  `Packages bundled into tap.bundle.mjs.\n\n${notices.join(`\n\n${'-'.repeat(72)}\n\n`)}\n`,
)
console.log(`bundled ${packages.size} packages`)
