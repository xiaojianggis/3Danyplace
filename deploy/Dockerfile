FROM mambaorg/micromamba:2.0.5
USER root
RUN mkdir -p /app /data && chown -R $MAMBA_USER:$MAMBA_USER /app /data
USER $MAMBA_USER
RUN micromamba install -y -n base -c conda-forge python=3.11 python-pdal pdal gdal geopandas shapely pyproj rasterio numpy scipy pip && micromamba clean --all --yes
ARG MAMBA_DOCKERFILE_ACTIVATE=1
COPY --chown=$MAMBA_USER:$MAMBA_USER requirements.txt /app/requirements.txt
RUN python -m pip install --no-cache-dir -r /app/requirements.txt
COPY --chown=$MAMBA_USER:$MAMBA_USER backend /app/backend
COPY --chown=$MAMBA_USER:$MAMBA_USER frontend /app/frontend
COPY --chown=$MAMBA_USER:$MAMBA_USER vendor/potree-src /app/vendor/potree-src
WORKDIR /app
ENV LIDAR_STUDIO_DATA=/data PYTHONUNBUFFERED=1 LIDAR_PROJ_DATA=/opt/conda/share/proj
CMD ["python", "-m", "uvicorn", "backend.website:app", "--host", "0.0.0.0", "--port", "8081", "--proxy-headers", "--forwarded-allow-ips", "*"]
