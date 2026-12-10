import React from 'react'
import cx from 'classnames'
import { util } from 'acme-utils/helpers'
import Local from './Local'

export default function Widget() {
  return <div className={cx('w')}>{util()}</div>
}
