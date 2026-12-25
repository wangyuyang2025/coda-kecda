FROM rust:bookworm@sha256:348bbd81d9ca743b08e1093f830fb4c0460cedbf34e99689bb8f68872a33efd8 AS build
WORKDIR /opt
ADD --checksum=sha256:4e5d430bc3da0ac290af65d97899923e08cb2941e95258d198666c8b752446f0 https://codeload.github.com/anthropics/rattle/tar.gz/3237c1496bb7566637d2bacf51c67d8c984d4e56 /tmp/source.tgz
ADD --checksum=sha256:b789cff3596df023e9e2111917d9581af5771f19610c300db3619bec0fd88441 https://github.com/aarondcarr/rattle-automata/releases/download/build-3237c1496/rattle-3237c1496-x86_64-linux.tar.gz /tmp/compiler.tgz
ADD --checksum=sha256:7f775b54bbec487efaf0f49ccda1d2ed02cd34f582edfdd6aeeec76e39ef585c https://releases.bazel.build/9.3.1/release/bazel-9.3.1-linux-x86_64 /usr/local/bin/bazel
RUN tar xzf /tmp/source.tgz --strip-components=1 && mkdir -p rattle/build && tar xOf /tmp/compiler.tgz rattle > rattle/build/rattle && chmod +x rattle/build/rattle /usr/local/bin/bazel
WORKDIR /opt/rattle
COPY runtime/BUILD.bazel runtime/
COPY runtime/src runtime/src
COPY runtime/proofs runtime/proofs
RUN --mount=type=cache,target=/root/.cache/bazel bazel --batch --host_jvm_args=-Xmx1500m build --define checked=off --jobs=2 --local_resources=memory=7000 --spawn_strategy=local //runtime:lesson && cp bazel-bin/runtime/lesson /lesson

FROM python:3.12-slim@sha256:0f59c3b79279cf86522808185036a94dea807d1588f3c954763aeb2b380e15d6
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/runtime
RUN mkdir /data && chown 10001:10001 /data
COPY --from=build /lesson /app/lesson
COPY runtime/*.py runtime/empty.sql runtime/
COPY deploy/*.py deploy/
COPY web web/
USER 10001:10001
ENTRYPOINT ["python","deploy/service.py"]
