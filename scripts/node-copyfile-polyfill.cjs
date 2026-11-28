const fs = require('node:fs')
const path = require('node:path')

const nativeCopyFileSync = fs.copyFileSync.bind(fs)
const nativeCopyFile = fs.promises.copyFile.bind(fs.promises)

function shouldFallback(err) {
  return err && (err.code === 'EPERM' || err.code === 'ENOSYS' || err.code === 'ENOTSUP')
}

function existingDestError(src, dest) {
  const err = new Error(`EEXIST: file already exists, copyfile '${src}' -> '${dest}'`)
  err.code = 'EEXIST'
  err.errno = -17
  err.syscall = 'copyfile'
  err.path = src
  err.dest = dest
  return err
}

fs.copyFileSync = function copyFileSyncWithDrvfsFallback(src, dest, mode) {
  try {
    return nativeCopyFileSync(src, dest, mode)
  } catch (err) {
    if (!shouldFallback(err)) throw err
    if (mode && (mode & fs.constants.COPYFILE_EXCL) && fs.existsSync(dest)) {
      throw existingDestError(src, dest)
    }
    fs.mkdirSync(path.dirname(dest), { recursive: true })
    fs.writeFileSync(dest, fs.readFileSync(src))
  }
}

fs.promises.copyFile = async function copyFileWithDrvfsFallback(src, dest, mode) {
  try {
    return await nativeCopyFile(src, dest, mode)
  } catch (err) {
    if (!shouldFallback(err)) throw err
    if (mode && (mode & fs.constants.COPYFILE_EXCL) && fs.existsSync(dest)) {
      throw existingDestError(src, dest)
    }
    await fs.promises.mkdir(path.dirname(dest), { recursive: true })
    await fs.promises.writeFile(dest, await fs.promises.readFile(src))
  }
}
