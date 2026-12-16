Installation
============

Requirements: Python 3.11 or newer and Django 5.2.

Stable release
--------------

```{sourceCode} console
$ uv add scrud-django
```

or, with pip:

```{sourceCode} console
$ pip install scrud-django
```

django-ninja is part of the base install. For Django REST Framework, install
the `drf` extra:

```{sourceCode} console
$ uv add "scrud-django[drf]"
```

The `search` extra (haystack) is deprecated in 0.22.0 and will be removed in
0.23.0 (see the README, "Search (deprecated)"). To use it until then, install
it:

```{sourceCode} console
$ uv add "scrud-django[search]"
```

From sources
------------

The sources are hosted on [GitLab](https://gitlab.com/dcharbon/scrud-django).

```{sourceCode} console
$ git clone https://gitlab.com/dcharbon/scrud-django.git
$ cd scrud-django
$ uv sync
```
