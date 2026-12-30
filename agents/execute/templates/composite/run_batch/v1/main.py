from plain_data_layer.runner import run


def run_batch(package_dir, config, output_dir):
    return run(package_dir, config, output_dir, mode="trial")
