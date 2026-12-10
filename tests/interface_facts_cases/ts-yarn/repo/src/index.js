const React = require('react')
const { util } = require('acme-utils')
require('acme-polyfill')
const path = require('path')
const Widget = require("./components/Widget")
const later = () => import('acme-lazy-chunk')
const notLiteral = require('acme-' + 'concat')
module.exports = { Widget, React, util, later };
