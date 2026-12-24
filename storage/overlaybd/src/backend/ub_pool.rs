//! Optional read-through path for immutable POSIX snapshot lowers. The SDK runs
//! in a separate process so a fault on a revoked mapping cannot kill ublk.
use crate::config::{LayerConfig, SnapshotRole};
use crate::virtual_file::VirtualFile;
use anyhow::{bail, ensure, Context, Result};
use async_trait::async_trait;
use bytes::Bytes;
use ring::digest::{digest, SHA256};
use serde::Deserialize;
use std::collections::HashSet;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixStream;
use tokio::sync::{Mutex, Semaphore};
use uuid::Uuid;

const BLOCK: u64 = 65536;
const MAX_INDEX: u64 = 32 << 20;
const DEADLINE: Duration = Duration::from_millis(250);

#[derive(Deserialize)]
struct Index {
    version: u32,
    generation: String,
    repository: PathBuf,
    entries: Vec<Entry>,
}

#[derive(Deserialize)]
struct Entry {
    token: String,
    snapshots: HashSet<Uuid>,
    role: SnapshotRole,
    digest: String,
    size: u64,
    blocks: Vec<String>,
}

struct Layer {
    role: SnapshotRole,
    digest: String,
    path: PathBuf,
    size: u64,
    blocks: Vec<[u8; 32]>,
    token: [u8; 16],
    snapshots: HashSet<Uuid>,
}

// The reader replaces index.json atomically. Existing opens retain immutable
// object tokens, so adding a child never invalidates the parent's reads.
struct Catalog {
    stamp: (u64, u64, i64, i64),
    layers: Vec<Arc<Layer>>,
}

pub(crate) struct Pool {
    dir: PathBuf,
    client: Arc<Client>,
    cached: Mutex<Option<Arc<Catalog>>>,
}

struct Client {
    socket: PathBuf,
    permits: Semaphore,
}

fn decode<const N: usize>(value: &str) -> Result<[u8; N]> {
    let mut bytes = [0; N];
    hex::decode_to_slice(value, &mut bytes)?;
    Ok(bytes)
}

impl Pool {
    pub(crate) fn new(dir: &Path) -> Self {
        Self {
            dir: dir.to_owned(),
            client: Arc::new(Client {
                socket: dir.join("read.sock"),
                permits: Semaphore::new(32),
            }),
            cached: Mutex::new(None),
        }
    }

    async fn catalog(&self) -> Result<Arc<Catalog>> {
        let dir = &self.dir;
        let mut cached = self.cached.lock().await;
        ensure!(dir.is_absolute(), "relative UB pool directory");
        let metadata = tokio::fs::symlink_metadata(dir).await?;
        ensure!(
            metadata.is_dir()
                && metadata.uid() == nix::unistd::geteuid().as_raw()
                && metadata.mode() & 0o077 == 0,
            "UB pool directory must be private"
        );
        let file = tokio::fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(dir.join("index.json"))
            .await?;
        let meta = file.metadata().await?;
        ensure!(
            meta.is_file() && meta.uid() == metadata.uid() && meta.mode() & 0o077 == 0,
            "untrusted UB index"
        );
        let stamp = (meta.dev(), meta.ino(), meta.ctime(), meta.ctime_nsec());
        if let Some(catalog) = cached.as_ref().filter(|c| c.stamp == stamp) {
            return Ok(catalog.clone());
        }
        let mut data = Vec::new();
        file.take(MAX_INDEX + 1).read_to_end(&mut data).await?;
        ensure!(data.len() as u64 <= MAX_INDEX, "UB index too large");
        let index: Index = serde_json::from_slice(&data)?;
        ensure!(
            index.version == 2 && index.repository.is_absolute(),
            "invalid UB index"
        );
        decode::<16>(&index.generation)?;
        let mut tokens = HashSet::new();
        let mut layers = Vec::new();
        for entry in index.entries {
            let token = decode(&entry.token)?;
            ensure!(
                tokens.insert(token) && !entry.snapshots.is_empty(),
                "invalid pool membership"
            );
            let hash = entry
                .digest
                .strip_prefix("sha256:")
                .context("invalid UB digest")?;
            decode::<32>(hash)?;
            ensure!(
                entry.size > 0 && entry.size.div_ceil(BLOCK) == entry.blocks.len() as u64,
                "invalid UB block count"
            );
            let path = index
                .repository
                .join("managed-layers")
                .join(format!("sha256_{hash}.overlaybd.commit"));
            layers.push(Arc::new(Layer {
                role: entry.role,
                path,
                digest: entry.digest,
                size: entry.size,
                blocks: entry
                    .blocks
                    .iter()
                    .map(|s| decode(s))
                    .collect::<Result<_>>()?,
                token,
                snapshots: entry.snapshots,
            }));
        }
        let catalog = Arc::new(Catalog { stamp, layers });
        *cached = Some(catalog.clone());
        Ok(catalog)
    }

    pub(crate) async fn wrap(
        &self,
        cfg: &LayerConfig,
        path: &Path,
        original: Arc<dyn VirtualFile>,
    ) -> Arc<dyn VirtualFile> {
        let Some(origin) = &cfg.snapshot_origin else {
            return original;
        };
        if cfg.file.is_empty() || !cfg.repo_blob_url.is_empty() {
            return original;
        }
        let Ok(snapshot) = Uuid::parse_str(&origin.snapshot) else {
            return original;
        };
        let catalog = match self.catalog().await {
            Ok(catalog) => catalog,
            Err(error) => {
                tracing::warn!(%error, "UB pool unavailable, keeping original lower path");
                return original;
            }
        };
        let Some(layer) = catalog.layers.iter().find(|l| {
            l.snapshots.contains(&snapshot)
                && l.role == origin.role
                && l.digest == cfg.digest
                && l.size == cfg.size
        }) else {
            return original;
        };
        if original.size().await.ok() != Some(layer.size)
            || tokio::fs::canonicalize(path).await.as_ref().ok() != Some(&layer.path)
        {
            return original;
        }
        Arc::new(PoolLower {
            snapshot,
            client: self.client.clone(),
            layer: layer.clone(),
            original,
            failed: AtomicBool::new(false),
        })
    }
}

struct PoolLower {
    snapshot: Uuid,
    client: Arc<Client>,
    layer: Arc<Layer>,
    original: Arc<dyn VirtualFile>,
    failed: AtomicBool,
}

impl PoolLower {
    // Bind each block to both the allocation and the authorized snapshot.
    async fn fetch(&self, block: u64, len: usize) -> Result<Bytes> {
        let mut stream = UnixStream::connect(&self.client.socket).await?;
        let mut request = [0u8; 36];
        request[..16].copy_from_slice(&self.layer.token);
        request[16..32].copy_from_slice(self.snapshot.as_bytes());
        request[32..].copy_from_slice(&u32::try_from(block)?.to_be_bytes());
        stream.write_all(&request).await?;
        let mut bytes = vec![0; len];
        stream.read_exact(&mut bytes).await?;
        Ok(Bytes::from(bytes))
    }

    // Stage the complete request privately. Never return a partially verified
    // prefix or mix a failed pool read with a suffix from the repository.
    async fn verified(&self, offset: u64, end: u64, pooled: bool) -> Result<Bytes> {
        let mut out = Vec::with_capacity((end - offset) as usize);
        for block in offset / BLOCK..end.div_ceil(BLOCK) {
            let start = block * BLOCK;
            let len = BLOCK.min(self.layer.size - start) as usize;
            let bytes = if pooled {
                self.fetch(block, len).await?
            } else {
                self.original.read_at(start, len).await?
            };
            ensure!(
                bytes.len() == len
                    && digest(&SHA256, &bytes).as_ref() == self.layer.blocks[block as usize],
                "invalid snapshot block"
            );
            let from = offset.saturating_sub(start) as usize;
            let to = (end - start).min(BLOCK) as usize;
            out.extend_from_slice(&bytes[from..to]);
        }
        Ok(Bytes::from(out))
    }

    fn role(&self) -> &'static str {
        match self.layer.role {
            SnapshotRole::Rootfs => "rootfs",
            SnapshotRole::Memory => "memory",
        }
    }
}

#[async_trait]
impl VirtualFile for PoolLower {
    async fn read_at(&self, offset: u64, len: usize) -> Result<Bytes> {
        if offset >= self.layer.size || len == 0 {
            return Ok(Bytes::new());
        }
        let end = offset.saturating_add(len as u64).min(self.layer.size);
        if !self.failed.load(Ordering::Relaxed) {
            if let Ok(_permit) = self.client.permits.try_acquire() {
                if let Ok(Ok(data)) =
                    tokio::time::timeout(DEADLINE, self.verified(offset, end, true)).await
                {
                    metrics::counter!("overlaybd_ub_pool_bytes_total", "role" => self.role(), "source" => "pool").increment(end - offset);
                    return Ok(data);
                }
                if !self.failed.swap(true, Ordering::Relaxed) {
                    tracing::warn!(
                        role = self.role(),
                        snapshot = %self.snapshot,
                        "UB pool read failed, using verified original until reopen"
                    );
                }
            }
        }
        metrics::counter!("overlaybd_ub_pool_fallback_total", "role" => self.role()).increment(1);
        let data = self.verified(offset, end, false).await?;
        metrics::counter!("overlaybd_ub_pool_bytes_total", "role" => self.role(), "source" => "origin").increment(end - offset);
        Ok(data)
    }

    async fn write_at(&self, _: u64, _: &[u8]) -> Result<usize> {
        bail!("UB snapshot lower is read-only")
    }

    async fn size(&self) -> Result<u64> {
        Ok(self.layer.size)
    }
    async fn sync(&self) -> Result<()> {
        self.original.sync().await
    }
    async fn seek_data(&self, offset: u64) -> Result<Option<u64>> {
        self.original.seek_data(offset).await
    }
    async fn seek_hole(&self, offset: u64) -> Result<Option<u64>> {
        self.original.seek_hole(offset).await
    }
    async fn evict_range(&self, offset: u64, len: u64) -> Result<()> {
        self.original.evict_range(offset, len).await
    }
    async fn evict_all(&self) -> Result<()> {
        self.original.evict_all().await
    }
    async fn fgetxattr(&self, name: &str) -> Result<Vec<u8>> {
        self.original.fgetxattr(name).await
    }
    async fn flistxattr(&self) -> Result<Vec<String>> {
        self.original.flistxattr().await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::backend::local::LocalFile;
    use tokio::net::UnixListener;

    struct Fixture {
        lower: PoolLower,
        path: PathBuf,
        socket: UnixListener,
        _dir: tempfile::TempDir,
    }

    fn fixture() -> Result<Fixture> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("original");
        let data = [vec![1; BLOCK as usize], vec![2; 7]].concat();
        std::fs::write(&path, &data)?;
        let socket = dir.path().join("read.sock");
        let listener = UnixListener::bind(&socket)?;
        let lower = PoolLower {
            snapshot: Uuid::from_bytes([2; 16]),
            layer: Arc::new(Layer {
                role: SnapshotRole::Memory,
                path: path.clone(),
                digest: String::new(),
                size: data.len() as u64,
                blocks: data
                    .chunks(BLOCK as usize)
                    .map(|b| digest(&SHA256, b).as_ref().try_into().unwrap())
                    .collect(),
                token: [1; 16],
                snapshots: HashSet::new(),
            }),
            client: Arc::new(Client {
                socket,
                permits: Semaphore::new(1),
            }),
            original: Arc::new(LocalFile::open_ro(&path)?),
            failed: AtomicBool::new(false),
        };
        Ok(Fixture {
            lower,
            path,
            socket: listener,
            _dir: dir,
        })
    }

    async fn reply(listener: &UnixListener, block: u32, data: &[u8]) -> Result<()> {
        let (mut conn, _) = listener.accept().await?;
        let mut header = [0; 36];
        conn.read_exact(&mut header).await?;
        assert_eq!(header[..16], [1; 16]);
        assert_eq!(header[16..32], [2; 16]);
        assert_eq!(header[32..], block.to_be_bytes());
        conn.write_all(data).await?;
        Ok(())
    }

    #[tokio::test]
    async fn invalid_or_missing_index_does_not_enable_pool() -> Result<()> {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir()?;
        std::fs::set_permissions(dir.path(), std::fs::Permissions::from_mode(0o700))?;
        let path = dir.path().join("index.json");
        let pool = Pool::new(dir.path());
        assert!(pool.catalog().await.is_err());
        std::fs::write(&path, b"{}")?;
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))?;
        assert!(pool.catalog().await.is_err());
        Ok(())
    }

    #[tokio::test]
    async fn cross_block_eof_and_empty_reads() -> Result<()> {
        let f = fixture()?;
        let replies = async {
            reply(&f.socket, 0, &vec![1; BLOCK as usize]).await?;
            reply(&f.socket, 1, &[2; 7]).await
        };
        let mut dst = [9; 16];
        let (read, sent) = tokio::join!(f.lower.read_at_into(BLOCK - 2, &mut dst), replies);
        sent?;
        assert_eq!(read?, 9);
        assert_eq!(&dst, &[1, 1, 2, 2, 2, 2, 2, 2, 2, 9, 9, 9, 9, 9, 9, 9]);
        assert!(f.lower.read_at(0, 0).await?.is_empty());
        assert!(f.lower.read_at(u64::MAX, usize::MAX).await?.is_empty());
        assert!(!f.lower.failed.load(Ordering::Relaxed));
        Ok(())
    }

    #[tokio::test]
    async fn short_or_corrupt_read_retries_origin_then_bypasses_pool() -> Result<()> {
        for response in [&[2; 3][..], &[3; 7][..]] {
            let f = fixture()?;
            let (read, sent) = tokio::join!(
                f.lower.read_at(BLOCK + 1, 20),
                reply(&f.socket, 1, response)
            );
            sent?;
            assert_eq!(read?.as_ref(), [2; 6]);
            assert!(f.lower.failed.load(Ordering::Relaxed));
            assert_eq!(f.lower.read_at(0, 4).await?.as_ref(), [1; 4]);
        }
        Ok(())
    }

    #[tokio::test]
    async fn full_retry_does_not_leak_verified_prefix_or_mix_sources() -> Result<()> {
        let f = fixture()?;
        std::fs::write(&f.path, [vec![0; BLOCK as usize], vec![2; 7]].concat())?;
        let replies = async {
            reply(&f.socket, 0, &vec![1; BLOCK as usize]).await?;
            reply(&f.socket, 1, &[3; 7]).await
        };
        let mut dst = [9; 8];
        let (read, sent) = tokio::join!(f.lower.read_at_into(BLOCK - 2, &mut dst), replies);
        sent?;
        assert!(read.is_err());
        assert_eq!(dst, [9; 8]);
        Ok(())
    }

    #[tokio::test]
    async fn stalled_helper_has_deadline() -> Result<()> {
        let f = fixture()?;
        let data =
            tokio::time::timeout(Duration::from_secs(2), f.lower.read_at(BLOCK, 7)).await??;
        assert_eq!(data.as_ref(), [2; 7]);
        assert!(f.lower.failed.load(Ordering::Relaxed));
        Ok(())
    }
}
