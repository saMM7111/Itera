from .fixtures import demo_snapshot


if __name__ == "__main__":
    print(demo_snapshot().model_dump_json(indent=2))
