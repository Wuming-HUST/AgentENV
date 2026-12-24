// Compile against the target SDK so Python never has to guess the ABI of
// ubsmem_options_t or ubs_mem_provider_t. Only the helper loads this library.
#include <ubs_mem.h>
#include <sys/mman.h>
#include <cerrno>
#include <cstring>

extern "C" int pool_init()
{
    ubsmem_options_t options{};
    int rc = ubsmem_init_attributes(&options);
    return rc == UBSM_OK ? ubsmem_initialize(&options) : rc;
}

extern "C" int pool_allocate(const char *name, size_t size, const char *host)
{
    ubs_mem_provider_t provider{};
    if (!host || !*host || std::strlen(host) >= sizeof(provider.host_name)) {
        return EINVAL;
    }
    std::memcpy(provider.host_name, host, std::strlen(host) + 1);
    provider.socket_id = provider.numa_id = provider.port_id = UINT32_MAX;
    return ubsmem_shmem_allocate_with_provider(&provider, name, size, 0600, UBSM_FLAG_CACHE);
}

extern "C" int pool_map(const char *name, size_t size, int write, void **address)
{
    int rc = ubsmem_shmem_map(nullptr, size, PROT_NONE, MAP_SHARED, name, 0, address);
    if (rc != UBSM_OK) {
        return rc;
    }
    rc = ubsmem_shmem_set_ownership(name, *address, size, write ? PROT_READ | PROT_WRITE : PROT_READ);
    if (rc != UBSM_OK) {
        int cleanup = ubsmem_shmem_unmap(*address, size);
        return cleanup == UBSM_OK ? rc : cleanup;
    }
    return 0;
}

extern "C" int pool_unmap(const char *name, size_t size, void *address)
{
    int rc = ubsmem_shmem_set_ownership(name, address, size, PROT_NONE);
    int cleanup = ubsmem_shmem_unmap(address, size);
    return rc == UBSM_OK ? cleanup : rc;
}

extern "C" int pool_free(const char *name) { return ubsmem_shmem_deallocate(name); }
extern "C" int pool_finish() { return ubsmem_finalize(); }
