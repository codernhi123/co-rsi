# Build on the verifier from its approved 950DT CANN/PyTorch-NPU development
# image. The base must include bash, python3, compiler/CMake, torch_npu and the
# SDK at /usr/local/Ascend/ascend-toolkit. Never pull images during a probe.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
USER root
WORKDIR /work
