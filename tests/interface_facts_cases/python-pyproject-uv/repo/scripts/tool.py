import click
from acme_pricing import quote


@click.command()
def main():
    print(quote(1))
