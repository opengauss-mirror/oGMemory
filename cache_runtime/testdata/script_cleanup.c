// Include the bridge to inspect its real allocation tracker after rejection.
#include <stdlib.h>
static int reject_malloc;
static void *cleanup_malloc(size_t size) {
  return reject_malloc ? NULL : malloc(size);
}
#define malloc cleanup_malloc
#include "../dynamic_native.c"
#undef malloc
#include <stdio.h>

static int mode;
static OvCacheScriptValueV1 array(size_t count) {
  OvCacheScriptValueV1 v = {0};
  v.kind = OV_CACHE_SCRIPT_ARRAY;
  v.items_len = count;
  v.items = (void *)host_alloc(count * sizeof(*v.items), _Alignof(OvCacheScriptValueV1));
  if (!v.items) abort();
  memset(v.items, 0, count * sizeof(*v.items));
  return v;
}
static OvCacheScriptValueV1 bytes(void) {
  OvCacheScriptValueV1 v = {0};
  v.kind = OV_CACHE_SCRIPT_BYTES;
  v.bytes = (OvCacheOwnedBufferV1){host_alloc(1, 1), 1};
  if (!v.bytes.data) abort();
  return v;
}
static int execute(void *p, OvCacheByteSliceV1 id, OvCacheByteSliceV1 source,
    const OvCacheByteSliceV1 *keys, size_t nk, const OvCacheByteSliceV1 *args,
    size_t na, OvCacheScriptValueV1 *out, OvCacheOwnedBufferV1 *error) {
  (void)p; (void)id; (void)source; (void)keys; (void)nk;
  (void)args; (void)na; (void)error;
  if (mode == 0) {
    *out = array(4097);
    for (size_t i = 0; i < out->items_len; i++) out->items[i] = bytes();
  } else if (mode == 1) {
    *out = array(1);
    OvCacheScriptValueV1 *cursor = out->items;
    for (int i = 0; i < 512; i++) {
      *cursor = array(1);
      cursor = cursor->items;
    }
    *cursor = bytes();
  } else if (mode == 2) {
    *out = array(2);
    out->items[0] = bytes();
    out->items[1] = array(1);
    out->items[1].items[0] = bytes();
    out->items_len = SIZE_MAX; // Inspect only the actual tracked array bounds.
  } else if (mode == 3) {
    *out = array(3);
    out->items[0] = *out; // A cycle and an aliased child must not double free.
    out->items[1] = bytes();
    out->items[2] = out->items[1];
  } else {
    *out = array(1);
    out->items[0] = bytes();
    reject_malloc = 1; // Cleanup must work even if temporary allocation fails.
  }
  return OV_CACHE_STATUS_OK;
}
int main(void) {
  const OvCacheProviderApiV1 api = {.execute_script = execute};
  NativeCache cache = {.api = &api};
  for (mode = 0; mode < 5; mode++) {
    NativeResult result = native_program(&cache, (OvCacheByteSliceV1){0},
        (OvCacheByteSliceV1){0}, NULL, 0, NULL, 0);
    if (result.status != OV_CACHE_STATUS_INVALID_DATA || allocations) {
      fprintf(stderr, "mode %d: status=%d, leaked allocations=%d\n", mode,
          result.status, allocations != NULL);
      return 1;
    }
  }
  return 0;
}
