# syntax=docker/dockerfile:1.29.0@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# The tools are built from source, because the result depends on their exact versions.
# "runtime" is the image that gets published. "test" is the same thing plus everything the tests need.
FROM python:3.15.3-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS base

# not the Python image, or each of its updates would build all the tools again. Both have to be the same Debian release
FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS build
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends \
    build-essential cmake git libbz2-dev libhwy-dev libjpeg62-turbo-dev liblcms2-dev liblzma-dev libpng-dev libx264-dev meson nasm ninja-build pkg-config xxd zlib1g-dev > /dev/null
ENV PKG_CONFIG_PATH=/out/lib/pkgconfig

FROM build AS svt-av1
ADD --checksum=462771f87694e959cc1d3f9addde23d7015662e3 https://github.com/AOMediaCodec/SVT-AV1.git#v4.3.1 /src
RUN cmake -S /src -B /build -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/out -DCMAKE_INSTALL_LIBDIR=lib -DBUILD_APPS=OFF -DBUILD_SHARED_LIBS=ON -DSVT_AV1_LTO=ON && ninja -C /build install

FROM build AS dav1d
ADD --checksum=fea5342874fecce9020b0580073962b1e4999b15 https://github.com/videolan/dav1d.git#1.6.0 /src
RUN meson setup /build /src --prefix=/out --libdir=lib --buildtype=release -Denable_tools=false -Denable_tests=false && ninja -C /build install

FROM build AS vmaf
ADD --checksum=f85a853692a8c730d0270cd733c8bb30b5b93b7c https://github.com/Netflix/vmaf.git#v3.2.1 /src
RUN meson setup /build /src/libvmaf --prefix=/out --libdir=lib --buildtype=release -Denable_tests=false -Denable_docs=false -Dbuilt_in_models=true && ninja -C /build install

FROM build AS ssimulacra2
ADD --checksum=fb5d0dbe866e5113d320666a09ddbc8d145b5fde https://github.com/cloudinary/ssimulacra2.git#v2.1 /src
RUN cmake -S /src/src -B /build -G Ninja -DCMAKE_BUILD_TYPE=Release && ninja -C /build ssimulacra2 && install -Ds /build/ssimulacra2 /out/bin/ssimulacra2

FROM build AS ffmpeg
COPY --from=svt-av1 /out /out
COPY --from=dav1d /out /out
COPY --from=vmaf /out /out
ADD --checksum=74e4393595cf2b5857f0da925c4e0dd74ea306e5 https://github.com/FFmpeg/FFmpeg.git#n9.1 /src
WORKDIR /src
RUN ./configure --prefix=/out --disable-autodetect --disable-debug --disable-doc --disable-ffplay --disable-network \
    --enable-bzlib --enable-iconv --enable-libdav1d --enable-libsvtav1 --enable-libvmaf --enable-libx264 --enable-gpl --enable-lzma --enable-zlib \
    || { tail -30 ffbuild/config.log; exit 1; }
RUN make -j"$(nproc)" install > /dev/null && find /out/lib -mindepth 1 -maxdepth 1 ! -name '*.so*' -exec rm -r {} +

FROM base AS tools
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends libhwy1t64 libjpeg62-turbo liblcms2-2 libpng16-16t64 libx264-164 tini > /dev/null && rm -rf /var/lib/apt/lists/*
COPY --from=ffmpeg /out/bin/ffmpeg /out/bin/ffprobe /usr/local/bin/
COPY --from=ffmpeg /out/lib/ /usr/local/lib/
COPY --from=ssimulacra2 /out/bin/ssimulacra2 /usr/local/bin/
COPY --from=ffmpeg /src/LICENSE.md /src/COPYING.GPLv2 /usr/local/share/licenses/ffmpeg/
COPY --from=svt-av1 /src/LICENSE*.md /src/PATENTS.md /usr/local/share/licenses/svt-av1/
COPY --from=dav1d /src/COPYING /usr/local/share/licenses/dav1d/
COPY --from=vmaf /src/LICENSE /usr/local/share/licenses/libvmaf/
COPY --from=ssimulacra2 /src/LICENSE /usr/local/share/licenses/ssimulacra2/
COPY requirements.txt /tmp/
RUN ldconfig && pip install --no-cache-dir --require-hashes --only-binary=:all: --root-user-action=ignore -r /tmp/requirements.txt && rm /tmp/requirements.txt
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 AV1_REENCODE_FFMPEG=/usr/local/bin/ AV1_REENCODE_S2=/usr/local/bin/ssimulacra2
WORKDIR /app

FROM tools AS test
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends postgresql-common > /dev/null && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y > /dev/null 2>&1 \
    && echo 'create_main_cluster = false' > /etc/postgresql-common/createcluster.conf \
    && apt-get install -y -qq --no-install-recommends dbus ffmpeg nfs-common nfs-ganesha nfs-ganesha-vfs postgresql-19 procps rpcbind > /dev/null \
    && useradd -u 1000 tester
# Debian's ffmpeg makes the clips, it has the old encoders
ENV AV1_REENCODE_PG=/usr/lib/postgresql/19/bin AV1_REENCODE_CLIPS=/usr/bin/
COPY *.py *.html /app/
COPY tests /app/tests
USER 1000:1000
CMD ["tests/run.sh"]

FROM tools AS runtime
LABEL org.opencontainers.image.source=https://github.com/philmichel/av1-reencode
LABEL org.opencontainers.image.description="Re-encodes a video library to AV1 and safely replaces the originals"
COPY LICENSE /usr/local/share/licenses/av1-reencode/
COPY *.py *.html /app/
ARG VERSION=dev
ENV AV1_REENCODE_VERSION=$VERSION
USER 1000:1000
RUN python3 fleet.py --help > /dev/null && python3 -c 'import media, psycopg; print(media.versions(), psycopg.pq.__impl__)' && ssimulacra2 2>&1 | grep -qi usage
ENTRYPOINT ["tini", "--", "python3", "/app/fleet.py"]
