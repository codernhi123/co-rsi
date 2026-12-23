FROM corsi-runtime-base:local
RUN if [ ! -d /opt/corsi-process ]; then cp -a /opt/corsi-backends/jiuwenswarm /opt/corsi-process; fi \
    && find /opt/corsi-process -type d -exec chmod a+rx {} + \
    && find /opt/corsi-process -type f -exec chmod a+r {} +
RUN /opt/corsi-env/bin/python -c "from pathlib import Path; p=Path('/opt/corsi-process/venv/lib/python3.12/site-packages'); files=[*p.glob('*.pth'),*p.glob('__editable__*.py'),*p.glob('*.egg-link')]; [(f.write_text(f.read_text().replace('/opt/corsi-backends/jiuwenswarm/', '/opt/corsi-process/'))) for f in files if '/opt/corsi-backends/jiuwenswarm/' in f.read_text()]"
COPY corsi /opt/corsi/corsi
COPY pyproject.toml /opt/corsi/pyproject.toml
COPY examples/kitchen_coop /opt/corsi/examples/kitchen_coop
RUN /opt/corsi-env/bin/python -c "import pathlib,site; paths=[pathlib.Path('/opt/corsi/examples'),*[pathlib.Path(p)/'examples' for p in site.getsitepackages()]]; [p.chmod(0o700) for p in paths if p.exists()]"
ENV PYTHONPATH="/opt/corsi"
WORKDIR /work
