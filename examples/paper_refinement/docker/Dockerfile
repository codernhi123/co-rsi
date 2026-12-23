# paper-tex:min - minimal TeX Live for PaperIntegrityGuard / PaperJudgeBenchmark builds (design D-08).
# Build: docker build -t paper-tex:min examples/paper_refinement/docker
# Run by latex.build with --network none, --cap-drop ALL, no shell escape.
FROM debian:bookworm-slim

ARG DEBIAN_MIRROR=http://deb.debian.org/debian
ARG TEX_PACKAGES="texlive-latex-base texlive-latex-recommended texlive-fonts-recommended texlive-bibtex-extra texlive-science latexmk chktex"
RUN sed -i "s|http://deb.debian.org/debian$|${DEBIAN_MIRROR}|" /etc/apt/sources.list.d/debian.sources \
 && apt-get -o Acquire::Retries=2 update \
 && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=2 install -y --no-install-recommends \
      ${TEX_PACKAGES} \
 && rm -rf /var/lib/apt/lists/* /usr/share/doc/*

# shell escape off globally, in addition to latexmk -no-shell-escape
RUN printf 'shell_escape = f\n' >> /etc/texmf/texmf.d/99-no-shell-escape.cnf && update-texmf

WORKDIR /work
