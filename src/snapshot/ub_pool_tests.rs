//! Exercise the real POSIX record, resolver, generated service configs and
//! OverlayBD layers. Only the shared segment is simulated by a mapped file.
use super::*;
use crate::cfg::{AppConfig, PosixFsBackendConfig};
use crate::digest::FileDigest;
use crate::repository::{BlobKey, DocumentKey, LayerRole};
use anyhow::{ensure, Result};
use overlaybd::backend::local::LocalFile;
use overlaybd::config::{load_image_config, ImageConfig, SnapshotRole, UpperConfig, UpperMode};
use overlaybd::helper::prepare_runtime_upper;
use overlaybd::index_file::{create_file_rw, LayerInfo};
use overlaybd::virtual_file::VirtualFile;
use overlaybd::{ImageFile, ImageService};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;
use tokio::process::Command;

const SIZE: usize = 192 * 1024;

async fn sealed(
    repo: &Path,
    byte: u8,
    len: usize,
    role: LayerRole,
) -> Result<(ManagedLayer, PathBuf)> {
    let data = repo.join("staging.data");
    let layer = create_file_rw(LayerInfo::new(
        Arc::new(LocalFile::new(&data)?),
        Some(Arc::new(LocalFile::new(repo.join("staging.index"))?)),
        SIZE as u64,
    ))
    .await?;
    layer.write_at(0, &vec![byte; len]).await?;
    layer.close_seal().await?;
    let info = FileDigest::describe(&data).await?;
    let key = BlobKey::Layer {
        digest: info.sha256.clone(),
        role,
    };
    let final_path = repo.join(key.posix_path());
    fs::rename(&data, &final_path)?;
    Ok((
        ManagedLayer {
            digest: info.sha256,
            size: info.size,
            uuid: None,
        },
        final_path,
    ))
}

fn seed_snapshot(repo: &Path, record: &SnapshotRecord) -> Result<()> {
    let record_path = repo.join(DocumentKey::SnapshotRecord(record.id.clone()).posix_path());
    fs::create_dir_all(record_path.parent().unwrap())?;
    fs::write(record_path, serde_json::to_vec(record)?)?;
    let snapshot = repo.join(BlobKey::posix_snapshot_dir(&record.id));
    fs::create_dir_all(&snapshot)?;
    let vm_state = snapshot.join(SNAPSHOT_ARTIFACT_LAYOUT.vm_state);
    fs::write(&vm_state, b"stub")?;
    let manifest = SandboxSnapshotManifest::new(
        FIRECRACKER_BACKEND,
        vm_state,
        snapshot.join(SNAPSHOT_ARTIFACT_LAYOUT.memory_image_config),
        SIZE as u64,
        snapshot.join(SNAPSHOT_ARTIFACT_LAYOUT.rootfs_image_config),
        SIZE as u64,
        &[],
    )?;
    fs::write(
        snapshot.join(SNAPSHOT_ARTIFACT_LAYOUT.firecracker_manifest),
        serde_json::to_vec(&manifest)?,
    )?;
    Ok(())
}

fn workspace(mut image: ImageConfig, root: &Path, name: &str) -> Result<ImageConfig> {
    let data = root.join(format!("{name}.data"));
    let index = root.join(format!("{name}.index"));
    prepare_runtime_upper(&data, Some(&index), SIZE as u64, UpperMode::LogStructured)?;
    image.upper = UpperConfig {
        data: data.display().to_string(),
        index: index.display().to_string(),
        ..Default::default()
    };
    Ok(image)
}

#[tokio::test]
async fn ub_pool_distributed_snapshot_isolation_and_failover() -> Result<()> {
    exercise_snapshot(false).await
}

#[tokio::test]
#[ignore = "requires the capability runner, ublk and AENV_UBLK_DAEMON_BINARY_PATH"]
async fn ub_pool_kernel_devices() -> Result<()> {
    exercise_snapshot(true).await
}

async fn exercise_snapshot(kernel_devices: bool) -> Result<()> {
    let temp = tempfile::tempdir()?;
    let root = temp.path();
    let repo = root.join("repository");
    fs::create_dir_all(repo.join("managed-layers"))?;
    let (disk, disk_path) = sealed(&repo, 0x11, SIZE, LayerRole::Rootfs).await?;
    let (ram, ram_path) = sealed(&repo, 0x22, SIZE, LayerRole::Memory).await?;
    let record = Arc::new(SnapshotRecord::mock_ready(CommittedSnapshot {
        rootfs_layers: vec![OverlaybdLayerRef::Managed(disk)],
        memory_layers: vec![ram],
        ..CommittedSnapshot::mock()
    }));
    seed_snapshot(&repo, &record)?;
    let node = root.join("node");
    let mut config = AppConfig::default();
    config.snapshot.local_cache_path = root.join("snapshots");
    config.backend.posix_fs = Some(PosixFsBackendConfig {
        snapshot_store: root.to_owned(),
    });
    config.image.cache.root_dir = root.join("cache");
    config.ublk.overlaybd.global_config_path = root.join("disk.json");
    config.memory_snapshot.overlaybd_global_config_path = root.join("ram.json");
    let (_, original_resolver) = backends::build_snapshot_backend_from_config(&config, None)?;
    let original = original_resolver.resolve(Arc::clone(&record)).await?;
    let old_path = &original.manifest().rootfs.image_config_path;
    assert!(load_image_config(old_path)?.lowers[0]
        .snapshot_origin
        .is_none());
    config.ublk.overlaybd.ub_pool_dir = Some(node.clone());
    crate::deps::write_generated_overlaybd_global_configs(&config, None)?;
    let (_, resolver) = backends::build_snapshot_backend_from_config(&config, None)?;
    let handle = resolver.resolve(Arc::clone(&record)).await?;
    let manifest = handle.manifest();
    assert_ne!(*old_path, manifest.rootfs.image_config_path);
    assert!(load_image_config(old_path)?.lowers[0]
        .snapshot_origin
        .is_none());
    let rootfs = load_image_config(&manifest.rootfs.image_config_path)?;
    let memory = load_image_config(&manifest.memory.image_config_path)?;
    assert_eq!(
        rootfs.lowers[0].snapshot_origin.as_ref().unwrap().role,
        SnapshotRole::Rootfs
    );
    assert_eq!(
        memory.lowers[0].snapshot_origin.as_ref().unwrap().role,
        SnapshotRole::Memory
    );

    let helper = || {
        let mut cmd = Command::new("python3");
        cmd.kill_on_drop(true)
            .arg("-B")
            .arg(concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/scripts/ub-pool/pool.py"
            ))
            .arg("--state")
            .arg(root.join("pool"));
        cmd
    };
    ensure!(
        helper()
            .args([
                "publish",
                "--backend",
                "file",
                "--budget-mib",
                "16",
                "--repository"
            ])
            .arg(&repo)
            .arg("--snapshot")
            .arg(record.id.to_string())
            .status()
            .await?
            .success(),
        "publish failed"
    );
    let mut reader = helper().args(["serve", "--node"]).arg(&node).spawn()?;
    tokio::time::timeout(Duration::from_secs(5), async {
        while !node.join("index.json").is_file() {
            ensure!(reader.try_wait()?.is_none(), "helper exited");
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        anyhow::Ok(())
    })
    .await??;
    let disk_service =
        ImageService::from_config_path(&config.ublk.overlaybd.global_config_path).await?;
    let ram_service =
        ImageService::from_config_path(&config.memory_snapshot.overlaybd_global_config_path)
            .await?;

    // With equal-sized invalid originals, an accidental bypass cannot pass.
    let disk_bytes = fs::read(&disk_path)?;
    let ram_bytes = fs::read(&ram_path)?;
    fs::write(&disk_path, vec![0; disk_bytes.len()])?;
    fs::write(&ram_path, vec![0; ram_bytes.len()])?;
    let a = ImageFile::open(
        workspace(rootfs.clone(), root, "A")?,
        disk_service.clone(),
        None,
    )
    .await?;
    let b = ImageFile::open(
        workspace(rootfs.clone(), root, "B")?,
        disk_service.clone(),
        None,
    )
    .await?;
    let mem = ImageFile::open(memory.clone(), ram_service.clone(), None).await?;
    assert_eq!(mem.read_at(0, SIZE).await?.as_ref(), vec![0x22; SIZE]);
    assert!(mem.write_at(0, &[0; 4096]).await.is_err());
    a.write_at(0, &[0x77; 4096]).await?;
    assert_eq!(b.read_at(0, 4096).await?.as_ref(), [0x11; 4096]);
    b.write_at(0, &[0x88; 4096]).await?;
    assert_eq!(a.read_at(0, 4096).await?.as_ref(), [0x77; 4096]);
    let mut stale = rootfs.clone();
    stale.lowers[0].snapshot_origin.as_mut().unwrap().snapshot = SnapshotId::generate().to_string();
    assert!(ImageFile::open(stale, disk_service.clone(), None)
        .await
        .is_err());
    let mut wrong = memory.clone();
    wrong.lowers[0].snapshot_origin.as_mut().unwrap().role = SnapshotRole::Rootfs;
    assert!(ImageFile::open(wrong, ram_service.clone(), None)
        .await
        .is_err());

    // Hot-publish a child on top of the now-corrupt parent originals. Reading
    // or copying either parent from the repository would fail verification.
    let mut layers = record.committed.clone().unwrap();
    let (disk_delta, disk_delta_path) = sealed(&repo, 0x55, 4096, LayerRole::Rootfs).await?;
    let (ram_delta, ram_delta_path) = sealed(&repo, 0x66, 4096, LayerRole::Memory).await?;
    layers
        .rootfs_layers
        .push(OverlaybdLayerRef::Managed(disk_delta));
    layers.memory_layers.push(ram_delta);
    let child = Arc::new(SnapshotRecord::mock_ready(layers));
    seed_snapshot(&repo, &child)?;
    let resolved = resolver.resolve(Arc::clone(&child)).await?;
    let wait_reader = || async {
        let published = fs::read(root.join("pool/index.json"))?;
        tokio::time::timeout(Duration::from_secs(5), async {
            while fs::read(node.join("index.json")).ok().as_ref() != Some(&published) {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
        .await?;
        anyhow::Ok(())
    };
    ensure!(
        helper()
            .args([
                "publish",
                "--backend",
                "file",
                "--budget-mib",
                "16",
                "--repository"
            ])
            .arg(&repo)
            .arg("--snapshot")
            .arg(child.id.to_string())
            .status()
            .await?
            .success(),
        "child publish failed"
    );
    wait_reader().await?;
    for delta in [&disk_delta_path, &ram_delta_path] {
        fs::write(delta, vec![0; fs::metadata(delta)?.len() as usize])?;
    }
    let runtime = resolved.manifest();
    if kernel_devices {
        exercise_devices(&config, root, manifest, runtime).await?;
    }
    let disk_child = ImageFile::open(
        load_image_config(&runtime.rootfs.image_config_path)?,
        disk_service.clone(),
        None,
    )
    .await?;
    let ram_child = ImageFile::open(
        load_image_config(&runtime.memory.image_config_path)?,
        ram_service.clone(),
        None,
    )
    .await?;
    assert_eq!(disk_child.read_at(0, 4096).await?.as_ref(), [0x55; 4096]);
    assert_eq!(ram_child.read_at(0, 4096).await?.as_ref(), [0x66; 4096]);
    assert_eq!(mem.read_at(0, 4096).await?.as_ref(), [0x22; 4096]);
    assert_eq!(a.read_at(0, 4096).await?.as_ref(), [0x77; 4096]);
    ensure!(
        helper()
            .args(["retire", "--snapshot"])
            .arg(record.id.to_string())
            .status()
            .await?
            .success(),
        "parent retirement failed"
    );
    wait_reader().await?;
    assert_eq!(disk_child.read_at(8192, 4096).await?.as_ref(), [0x11; 4096]);
    assert_eq!(ram_child.read_at(8192, 4096).await?.as_ref(), [0x22; 4096]);
    // The retired UUID cannot reuse a still-live child's common layers.
    assert!(ImageFile::open(memory.clone(), ram_service, None)
        .await
        .is_err());
    fs::write(&disk_path, disk_bytes)?;
    reader.kill().await?;
    assert_eq!(a.read_at(8192, 4096).await?.as_ref(), [0x11; 4096]);
    // Both sources bad. No zeros may be returned as a successful read.
    assert!(mem.read_at(8192, 4096).await.is_err());
    fs::write(&ram_path, ram_bytes)?;
    assert_eq!(mem.read_at(8192, 4096).await?.as_ref(), [0x22; 4096]);
    Ok(())
}

// No KVM required. Exercise the daemon's runtime rewrite, queue-local reads,
// and MAP_PRIVATE on a real read-only ublk device with disposable test files.
async fn exercise_devices(
    config: &AppConfig,
    root: &Path,
    parent: &SandboxSnapshotManifest,
    child: &SandboxSnapshotManifest,
) -> Result<()> {
    use uvm_ublk_daemon::{
        CreateOverlaybdRuntimeDeviceRequest, UblkDaemonClient, UblkDaemonSpawnConfig,
    };
    let global = &config.ublk.overlaybd.global_config_path;
    let binary = PathBuf::from(std::env::var("AENV_UBLK_DAEMON_BINARY_PATH")?);
    let resize_global = config.resolved_overlaybd_resize_global_config_path();
    let daemon = UblkDaemonClient::new(UblkDaemonSpawnConfig {
        binary_path: &binary,
        socket_path: root.join("daemon.sock"),
        global_config: global,
        resize_global_config: &resize_global,
        app_config: None,
        log_file: None,
        metrics_listen_addr: "",
        pool_config: None,
        p2p_publish_url: None,
        runtime_device_timeout: Duration::from_secs(120),
        recovery_enabled: false,
        qpl_job_pool_size: None,
        qpl_direct_decompress: None,
    })
    .await?;
    let result = async {
        let mut probe = Command::new("python3");
        probe
            .arg("-c")
            .arg(include_str!("../../scripts/ub-pool/tests/kernel_probe.py"))
            .arg(SIZE.to_string());
        let mut ids = Vec::new();
        for manifest in [parent, child] {
            let (memory_id, memory) = daemon
                .create_overlaybd(
                    &manifest.memory.image_config_path,
                    &config.memory_snapshot.overlaybd_global_config_path,
                )
                .await?;
            ids.push(memory_id);
            probe.arg(memory);
        }
        for (name, manifest) in [("a", parent), ("b", parent), ("c", child)] {
            let source = &manifest.rootfs.image_config_path;
            let runtime_dir = root.join(name);
            let disk = daemon
                .create_overlaybd_runtime_device(CreateOverlaybdRuntimeDeviceRequest {
                    source_image_config: source,
                    global_config: global,
                    runtime_dir: &runtime_dir,
                    read_only: false,
                    runtime_upper_mode: UpperMode::HybridLogStructured,
                    requested_virtual_size: None,
                    known_source_virtual_size: Some(SIZE as u64),
                    allow_shrink: false,
                })
                .await?;
            ids.push(disk.dev_id);
            probe.arg(disk.device_path);
        }
        let status = probe
            .env_remove("PYTHONOPTIMIZE")
            .kill_on_drop(true)
            .status()
            .await?;
        for id in ids {
            daemon.delete(id).await?;
        }
        ensure!(status.success(), "ublk probe failed");
        anyhow::Ok(())
    }
    .await;
    daemon.shutdown().await?;
    result
}
