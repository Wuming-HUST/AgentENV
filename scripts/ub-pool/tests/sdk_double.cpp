// Test double linked ONLY by test_pool.py. No UB device or SDK daemon is used.
#include <ubs_mem.h>
#include <sys/mman.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#include <cstring>
#include <string>
#include <unordered_map>

namespace {
bool initialized = false;
struct Mapping {
    size_t length;
    int protection;
};
std::unordered_map<void *, Mapping> mappings;
std::string path(const char *name) { return std::string(TEST_POOL_DIR) + "/" + name; }
}

int ubsmem_init_attributes(ubsmem_options_t *options) { return options ? 0 : 1; }

int ubsmem_initialize(const ubsmem_options_t *options)
{
    if (!options || initialized) return 1;
    initialized = true;
    return 0;
}

int ubsmem_finalize()
{
    if (!initialized || !mappings.empty()) return 1;
    initialized = false;
    return 0;
}

int ubsmem_shmem_allocate_with_provider(const ubs_mem_provider_t *provider, const char *name,
                                       size_t size, mode_t mode, uint64_t flags)
{
    if (!initialized || std::strcmp(provider->host_name, "node-a") ||
        provider->socket_id != UINT32_MAX || provider->numa_id != UINT32_MAX ||
        provider->port_id != UINT32_MAX || mode != 0600 || flags != UBSM_FLAG_CACHE ||
        size == 0 || size % (4U << 20)) return 1;
    int fd = open(path(name).c_str(), O_CREAT | O_EXCL | O_RDWR, mode);
    if (fd < 0) return 1;
    int rc = ftruncate(fd, size);
    close(fd);
    return rc;
}

int ubsmem_shmem_map(void *addr, size_t size, int prot, int flags, const char *name,
                     off_t offset, void **out)
{
    if (!initialized || addr || prot != PROT_NONE || flags != MAP_SHARED || offset) return 1;
    int fd = open(path(name).c_str(), O_RDWR);
    if (fd < 0) return 1;
    void *p = mmap(nullptr, size, prot, flags, fd, 0);
    close(fd);
    if (p == MAP_FAILED) return 1;
    *out = p;
    mappings.emplace(p, Mapping{size, PROT_NONE});
    return 0;
}

int ubsmem_shmem_set_ownership(const char *, void *addr, size_t size, int prot)
{
    auto it = mappings.find(addr);
    if (it == mappings.end() || size != it->second.length ||
        ((it->second.protection == PROT_NONE) == (prot == PROT_NONE))) return 1;
    it->second.protection = prot;
    return mprotect(addr, size, prot);
}

int ubsmem_shmem_unmap(void *addr, size_t size)
{
    auto it = mappings.find(addr);
    if (it == mappings.end() || size != it->second.length || it->second.protection != PROT_NONE) return 1;
    mappings.erase(it);
    return munmap(addr, size);
}

int ubsmem_shmem_deallocate(const char *name)
{
    return initialized && mappings.empty() ? unlink(path(name).c_str()) : 1;
}

int ubsmem_shmem_lookup(const char *name, ubsmem_shmem_info_t *info)
{
    if (!initialized || !info || std::strlen(name) > MAX_SHM_NAME_LENGTH) return 1;
    struct stat st{};
    if (stat(path(name).c_str(), &st)) return UBSM_ERR_NOT_FOUND;
    std::memcpy(info->name, name, std::strlen(name) + 1);
    info->size = st.st_size;
    info->mem_num = 1;
    info->mem_unit_size = st.st_size;
    info->mem_id_list[0] = st.st_ino;
    return 0;
}
