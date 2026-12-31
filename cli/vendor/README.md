# Kunpeng FAISS wheel

The local and headless setup wizard can install this wheel on compatible Linux
AArch64 hosts running CPython 3.11. See the [FAISS guide](../../docs/integrations/backends/faiss_en.md)
for the runtime libraries and fallback behavior.

The wheel combines [FAISS v1.8.0](https://github.com/facebookresearch/faiss/tree/v1.8.0)
with the [BoostKit v1.1.0 equivalent patch](https://gitcode.com/boostkit/faiss/blob/v1.1.0/0002-faiss_1.8.0-optimize-eqv.patch)
at commit `5aefa1b064d776b9a9e12723ac38c98a6254c3e8`. The patch SHA-256 is
`33a5d1f6572c77e69a6ac317e43c8f2439537ac2419f99f2972bd5c1d79f97a0`.
The wheel includes the MIT and Apache-2.0 license texts.

The build targets Debian 12 with Clang 18.1.6, SWIG 4.2.1, NumPy 2.4.3 headers,
OpenBLAS and LLVM OpenMP. KRL is enabled in both the library and bindings, with
GPU and optional SVE2 support disabled. The SWIG interface omits
`faiss::IndexHNSW::requant` because BoostKit declares it without a definition.

When replacing the wheel, update the filename and SHA-256 in
[faiss_install.py](../lib/faiss_install.py) and the exact filename in the
large-file check. Verify the packaged wheel on the target CPU before release.
