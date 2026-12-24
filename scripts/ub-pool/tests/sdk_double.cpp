// Test double linked ONLY by test_pool.py. No UB device or SDK daemon is used.
#include <ubs_mem.h>
#include <sys/mman.h>
#include <fcntl.h>
#include <unistd.h>
#include <cstring>
#include <string>

namespace {
bool initialized = false;
void *mapping = nullptr;
size_t length = 0;
int protection = PROT_NONE;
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
    if (!initialized || mapping) return 1;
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
    if (!initialized || mapping || addr || prot != PROT_NONE || flags != MAP_SHARED || offset) return 1;
    int fd = open(path(name).c_str(), O_RDWR);
    if (fd < 0) return 1;
    void *p = mmap(nullptr, size, prot, flags, fd, 0);
    close(fd);
    if (p == MAP_FAILED) return 1;
    *out = mapping = p;
    length = size;
    return 0;
}

int ubsmem_shmem_set_ownership(const char *, void *addr, size_t size, int prot)
{
    if (addr != mapping || size != length || ((protection == PROT_NONE) == (prot == PROT_NONE))) return 1;
    protection = prot;
    return mprotect(addr, size, prot);
}

int ubsmem_shmem_unmap(void *addr, size_t size)
{
    if (addr != mapping || size != length || protection != PROT_NONE) return 1;
    mapping = nullptr;
    return munmap(addr, size);
}

int ubsmem_shmem_deallocate(const char *name)
{
    return initialized && !mapping ? unlink(path(name).c_str()) : 1;
}
